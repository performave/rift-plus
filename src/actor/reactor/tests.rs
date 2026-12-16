use objc2_core_foundation::{CGPoint, CGSize};
use test_log::test;

use super::testing::*;
use super::*;
use crate::actor::app::{AppThreadHandle, Request, pid_t};
use crate::actor::wm_controller::WmEvent;
use crate::common::config::{LayoutMode, OuterGaps, WorkspaceSelector};
use crate::layout_engine::systems::{LayoutSystem, WindowChange};
use crate::layout_engine::{Direction, LayoutCommand, LayoutEvent};
use crate::model::window_store::NativeFullscreenTransition;
use crate::sys::app::{AppInfo, WindowInfo};
use crate::sys::geometry::{Round, SameAs};
use crate::sys::window_server::WindowServerId;

fn frame_writes(apps: &mut Apps) -> Vec<(WindowId, CGRect)> {
    apps.requests()
        .into_iter()
        .filter_map(|request| match request {
            Request::SetWindowFrames(frames, ..) => Some(frames),
            _ => None,
        })
        .flatten()
        .collect()
}

#[track_caller]
fn next_raise(raises: &mut actor::Receiver<raise_manager::Event>) -> RaiseRequest {
    let raise_manager::Event::RaiseRequest(request) = raises.try_recv().expect("expected raise").1
    else {
        panic!("expected ordinary raise");
    };
    request
}

fn active_container_tree(reactor: &Reactor, space: SpaceId) -> rift_protocol::ContainerTreeNode {
    reactor.query_layout_state(Some(space.get()), None).unwrap().container_tree
}

#[test]
fn startup_ready_waits_for_queryable_authoritative_space_and_fires_once() {
    let mut reactor = test_reactor_with_workspace_count(9);
    reactor.config.settings.default_disable = true;
    let (tx, mut rx) = tokio::sync::oneshot::channel();
    reactor.startup_ready = Some(tx);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);

    reactor.handle_event(space_state_event(vec![screen], vec![None]));
    assert!(matches!(
        rx.try_recv(),
        Err(tokio::sync::oneshot::error::TryRecvError::Empty)
    ));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    assert_eq!(rx.try_recv(), Ok(()));
    assert!(reactor.startup_ready.is_none());
    assert_eq!(reactor.test_default_query_space(), Some(space));
    assert_eq!(reactor.query_workspaces(None).len(), 9);
    assert_eq!(
        reactor.query_layout_state(None, None).unwrap().space_id,
        space.get()
    );

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    assert!(reactor.startup_ready.is_none());
}

#[test]
fn window_added_at_its_target_publishes_membership_without_writing_a_frame() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, Vec::new());
    let (tx, mut broadcasts) = actor::channel();
    reactor.communication_manager.event_broadcaster = tx;
    apps.requests();

    let window = WindowId::new(1, 1);
    let info = make_window_info(screen, Some(WindowServerId::new(10001)), "Existing frame", None);
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::WindowCreated(window, info, None, None));

    assert_eq!(&reactor.layout_calculations[before..], &[space]);
    assert!(
        !apps
            .requests()
            .iter()
            .any(|request| matches!(request, Request::SetWindowFrames(..)))
    );
    let events: Vec<_> = std::iter::from_fn(|| broadcasts.try_recv().ok())
        .map(|(_, event)| event)
        .collect();
    assert_eq!(
        events
            .iter()
            .filter(|event| matches!(
                event,
                BroadcastEvent::WindowsChanged { space_id, windows, .. }
                    if *space_id == space.get() && windows == &[window.to_debug_string()]
            ))
            .count(),
        1
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| matches!(
                event, BroadcastEvent::LayoutChanged { space_id, .. } if *space_id == space.get()
            ))
            .count(),
        1
    );
}

#[test]
fn pinning_a_dormant_workspace_publishes_the_source_replacement() {
    let (_, mut reactor, a, b) = two_displays(shared_settings());
    let moved = reactor.layout_manager.layout_engine.workspaces().active_workspace(b).unwrap();
    reactor
        .layout_manager
        .layout_engine
        .workspaces_mut()
        .create_workspace(b, Some("Dormant replacement".into()))
        .unwrap();
    let next = SpaceId::new(3);
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(next)],
        |snapshot| {
            snapshot.display_space_ids.insert("test-display-1".into(), vec![b, next]);
            snapshot.membership_complete = true;
        },
    ));
    assert!(reactor.space_state.screen_by_space(b).is_none());
    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    assert_eq!(workspaces.active_workspace(b), Some(moved));
    let mut config = reactor.config.clone();
    config
        .virtual_workspaces
        .workspace_rules
        .push(crate::common::config::WorkspaceLayoutRule {
            workspace: WorkspaceSelector::Name(workspaces[moved].name.clone()),
            layout: None,
            display: Some(vec!["test-display-0".into()]),
        });
    let (tx, mut broadcasts) = actor::channel();
    reactor.communication_manager.event_broadcaster = tx;

    reactor.handle_event(Event::ConfigUpdated(config));

    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    assert_eq!(workspaces[moved].space, a);
    let replacement = workspaces.active_workspace(b).expect("source still owns a workspace");
    assert_ne!(moved, replacement);
    use rift_protocol::EventKind::{WindowsChanged, WorkspaceChanged};
    let mut events: Vec<_> = std::iter::from_fn(|| broadcasts.try_recv().ok())
        .filter_map(|(_, event)| match event {
            BroadcastEvent::WorkspaceChanged { space_id, workspace_id, .. }
            | BroadcastEvent::WindowsChanged { space_id, workspace_id, .. } => {
                Some((space_id, event.kind(), workspace_id))
            }
            _ => None,
        })
        .collect();
    events.sort_by_key(|&(space, _, _)| space);
    let destination = protocol_workspace_id(workspaces.active_workspace(a).unwrap());
    let source = protocol_workspace_id(replacement);
    assert_eq!(events, [
        (a.get(), WorkspaceChanged, destination),
        (a.get(), WindowsChanged, destination),
        (b.get(), WorkspaceChanged, source),
        (b.get(), WindowsChanged, source),
    ]);
}

#[test]
fn discovery_commits_three_affected_displays_and_delivers_one_focus() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        app_rules: vec![crate::common::config::AppWorkspaceRule {
            app_id: Some("com.testapp1".into()),
            title_substring: Some("Focus this window".into()),
            focus: true,
            workspace: Some(WorkspaceSelector::Index(1)),
            ..Default::default()
        }],
        ..Default::default()
    };
    let mut reactor = test_reactor_with_workspace_settings(&settings);
    let mut apps = Apps::new();
    let spaces = [1, 2, 3, 4].map(SpaceId::new);
    let screens = [0., 1000., 2000., 3000.]
        .map(|x| CGRect::new(CGPoint::new(x, 0.), CGSize::new(1000., 800.)));
    reactor.handle_event(space_state_event(screens.to_vec(), spaces.map(Some).to_vec()));
    reactor.handle_events(apps.make_app(1, Vec::new()));
    let (tx, mut raises) = actor::channel();
    reactor.communication_manager.raise_manager_tx = tx;

    let visible = [1, 2, 3].map(|idx| WindowId::new(1, idx));
    let windows = visible
        .into_iter()
        .zip(screens)
        .map(|(wid, frame)| {
            let idx = wid.idx.get();
            let title = if idx == 2 {
                "Focus this window"
            } else {
                "Tiled window"
            };
            (
                wid,
                make_window_info(
                    frame,
                    Some(WindowServerId::new(10000 + idx)),
                    title,
                    Some("com.testapp1"),
                ),
            )
        })
        .collect();
    reactor.layout_calculations.clear();
    reactor.discover_test_windows(1, windows, visible.to_vec());

    assert_eq!(reactor.layout_calculations, spaces[..3]);
    let request = next_raise(&mut raises);
    assert_eq!(
        request.focus_window.map(|(window, _)| window),
        Some(WindowId::new(1, 2))
    );
    assert_eq!(request.focus_quiet, Quiet::Yes);
    assert!(raises.try_recv().is_err());
}

#[test]
fn a_reconciliation_error_still_finishes_applied_membership() {
    let (mut reactor, window, _, space, _, _) = reactor_with_window_on_space1();
    let (tx, mut broadcasts) = actor::channel();
    reactor.communication_manager.event_broadcaster = tx;
    let mut changes = Changes::default();
    let mut invalid = reactor.config.clone();
    invalid.virtual_workspaces.default_workspace_count = 0;
    let before = reactor.layout_calculations.len();

    reactor.reconcile_layout_event(&mut changes, LayoutEvent::WindowAdded(space, window));
    let error = reactor.dispatch(Event::ConfigUpdated(invalid), &mut changes).unwrap_err();
    reactor.finish(changes, None, Some(error));

    assert_eq!(&reactor.layout_calculations[before..], &[space]);
    assert!(
        std::iter::from_fn(|| broadcasts.try_recv().ok()).any(|(_, event)| matches!(
            event, BroadcastEvent::WindowsChanged { windows, .. }
                if windows == [window.to_debug_string()]
        ))
    );
}

#[test]
fn geometry_commands_request_arrangement_without_camera_movement() {
    let (mut reactor, _, _, _, _, _) = reactor_with_window_on_space1();
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    for command in [
        LayoutCommand::MoveNode(Direction::Left),
        LayoutCommand::ResizeWindowBy { amount: 0.1 },
        LayoutCommand::ToggleOrientation,
        LayoutCommand::Balance,
        LayoutCommand::JoinWindow(Direction::Right),
        LayoutCommand::CenterSelection,
        LayoutCommand::AdjustMasterRatio(0.1),
    ] {
        let before = reactor.layout_calculations.len();
        reactor.handle_test_layout_command(command.clone());
        assert_eq!(reactor.layout_calculations.len() - before, 1, "{command:?}");
    }
}

#[test]
fn scrolling_resize_places_the_new_geometry_on_the_first_frame() {
    use crate::actor::app::FrameMode;
    use crate::layout_engine::ResizeOrientation::Horizontal;

    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let left = WindowId::new(1, 1);
    let right = WindowId::new(2, 1);
    for (selected, command, width) in [
        (left, LayoutCommand::ResizeWindowShrink(Horizontal), 450.),
        (right, LayoutCommand::ResizeWindowGrow(Horizontal), 550.),
    ] {
        let (mut apps, mut reactor) = test_context();
        let layout = &mut reactor.config.settings.layout;
        layout.gaps = Default::default();
        layout.scrolling.animate = Some(true);
        layout.scrolling.column_width_ratio = 0.5;
        layout.scrolling.preserve_window_sizes = false;
        reactor.layout_manager.layout_engine.set_layout_settings(layout);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Scrolling,
        });
        apps.make_app_and_settle(&mut reactor, 1, make_windows(1));
        apps.make_app_and_settle(&mut reactor, 2, make_windows(1));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, selected));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(
            apps.windows[&left].frame.max().x,
            apps.windows[&right].frame.origin.x
        );
        assert_eq!(apps.windows[&right].frame.max().x, screen.max().x);

        let (sender, receiver) = super::animation::AnimationSender::channel();
        reactor.animation_tx = Some(sender);
        reactor.handle_test_layout_command(command);
        let mut presenter = super::animation::AnimationManager::new();
        for message in receiver.commands.try_iter() {
            presenter.handle_message(message);
        }
        presenter.tick_at(Instant::now());
        let requests = apps.requests();
        for request in &requests {
            if let Request::SetWindowFrames(frames, _, FrameMode::Full, ..) = request {
                for &(window, frame) in frames {
                    if window == selected {
                        assert!(
                            frame.origin.x >= screen.origin.x && frame.max().x <= screen.max().x,
                            "resizing a fully visible column requested a frame outside the screen: {frame:?}"
                        );
                    }
                }
            }
        }
        apps.simulate_events_for_requests(requests);

        assert_eq!(apps.windows[&selected].frame.size.width, width);
        assert_eq!(
            apps.windows[&left].frame.max().x,
            apps.windows[&right].frame.origin.x
        );
    }
}

#[test]
fn no_op_layout_command_does_not_schedule_arrange() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

    let before = reactor.layout_calculations.len();
    reactor.handle_test_layout_command(LayoutCommand::MoveFocus(Direction::Left));
    assert_eq!(reactor.layout_calculations.len(), before);
}

#[test]
fn combined_inventory_geometry_changes_arrange_and_notify_once() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
    apps.requests();
    let (tx, rx) = super::animation::AnimationSender::channel();
    reactor.animation_tx = Some(tx);
    reactor.config.settings.animate = true;
    let (tx, mut broadcasts) = crate::actor::channel();
    reactor.communication_manager.event_broadcaster = tx;
    let windows: Vec<_> = (1..=3).map(|idx| WindowId::new(1, idx)).collect();
    let observed = windows
        .iter()
        .map(|&wid| {
            let mut info = reactor.state.windows.window(wid).unwrap().info.clone();
            info.frame.origin.x += 40.0;
            (wid, info)
        })
        .collect();
    let before = reactor.layout_calculations.len();
    reactor.discover_test_windows(1, observed, windows.clone());
    assert_eq!(reactor.layout_calculations.len() - before, 1);
    let message = rx.commands.try_recv().expect("animation command");
    assert!(matches!(message, super::animation::Message::Replace(_)));
    assert!(rx.commands.try_recv().is_err(), "duplicate animation command");
    super::animation::AnimationManager::new().handle_message(message);
    let mut animated: Vec<_> = apps
        .requests()
        .into_iter()
        .filter_map(|request| match request {
            Request::BeginWindowAnimation(window, _) => Some(window),
            _ => None,
        })
        .collect();
    animated.sort();
    assert_eq!(animated, windows);
    assert_eq!(
        std::iter::from_fn(|| broadcasts.try_recv().ok())
            .filter(|(_, event)| matches!(event, BroadcastEvent::LayoutChanged { .. }))
            .count(),
        1
    );
}

#[test]
fn membership_removal_events_retile_once_and_ignore_repeated_notifications() {
    for kind in 0..3 {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
        let removed = WindowId::new(1, 2);
        let wsid = reactor.test_window_server_id(removed);
        let event = || match kind {
            0 => Event::WindowMinimized(removed),
            1 => Event::WindowDestroyed(removed),
            _ => Event::WindowClosed(wsid),
        };
        let before = reactor.layout_calculations.len();
        reactor.handle_event(event());
        assert_eq!(reactor.layout_calculations.len() - before, 1, "{:?}", event());
        reactor.handle_event(event());
        assert_eq!(reactor.layout_calculations.len() - before, 1);
        apps.simulate_until_quiet(&mut reactor);
        let layout = test_layout(&mut reactor, space, screen);
        assert_eq!(layout.len(), 1);
        assert_eq!(layout[0].0, WindowId::new(1, 1));
        assert!(apps.windows[&layout[0].0].frame.same_as(layout[0].1));
    }
}

#[test]
fn inventory_does_not_replace_geometry_owned_by_pending_rift_transaction() {
    let (mut reactor, wid, wsid, _, _, frame) = reactor_with_window_on_space1();
    reactor.discover_test_windows(
        wid.pid,
        vec![(wid, make_window_info(frame, Some(wsid), "Window", None))],
        vec![wid],
    );
    let layout_updates = reactor.layout_calculations.len();

    let mut target = frame;
    target.origin.x = 200.0;
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, target);

    let mut parked = frame;
    parked.origin.x += frame.size.width;
    reactor.discover_test_windows(
        wid.pid,
        vec![(wid, make_window_info(parked, Some(wsid), "Window", None))],
        vec![wid],
    );

    assert!(
        reactor.state.windows.window(wid).unwrap().frame_monotonic.same_as(frame),
        "inventory must not feed a transient Rift-owned frame back into model geometry"
    );
    assert_eq!(reactor.transaction_manager.get_target_frame(wsid), Some(target));
    assert_eq!(
        reactor.layout_calculations.len(),
        layout_updates,
        "a passive inventory refresh must not schedule another arrange"
    );

    reactor.transaction_manager.clear_target_for_window(wsid);
    reactor.discover_test_windows(
        wid.pid,
        vec![(wid, make_window_info(parked, Some(wsid), "Window", None))],
        vec![wid],
    );
    assert!(
        reactor.state.windows.window(wid).unwrap().frame_monotonic.same_as(frame),
        "after inventory geometry becomes authoritative, arrange must restore the tiled frame"
    );
    assert_eq!(
        reactor.transaction_manager.get_target_frame(wsid),
        Some(frame),
        "the authoritative inventory change must trigger a corrective frame transaction"
    );
    assert_eq!(
        reactor.layout_calculations.len(),
        layout_updates + 1,
        "an authoritative inventory geometry change must still arrange once"
    );
}

#[test]
fn layout_query_exposes_active_and_inactive_workspace_container_trees() {
    let mut reactor = test_reactor();
    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(space, screen.size));
    for window in [WindowId::new(42, 1), WindowId::new(42, 2)] {
        reactor.insert_test_window_state(window, screen, None, true);
        reactor.assign_test_window_to_active_workspace(space, window);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, window));
    }

    let state = reactor.query_layout_state(None, None).expect("layout state");
    assert_eq!(state.space_id, space.get());
    assert!(state.is_active_workspace);
    assert_eq!(state.selected_window, state.container_tree.children[1].window_id);
    assert_eq!(
        state.container_tree.node_type,
        rift_protocol::ContainerNodeType::Container
    );
    assert_eq!(state.container_tree.children.len(), 2);
    assert!(state.container_tree.frame.size.width > 0.0);
    assert!(state.container_tree.frame.size.height > 0.0);
    assert!(state.container_tree.children.iter().all(|node| node.frame.size.width > 0.0));
    assert!(state.container_tree.children.iter().all(|node| node.frame.size.height > 0.0));
    assert_eq!(
        state
            .container_tree
            .children
            .iter()
            .filter(|node| node.window_id.is_some())
            .count(),
        2
    );

    let original_workspace = state.workspace_id;
    reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(Some(false)));
    let inactive = reactor
        .query_layout_state(Some(space.get()), Some(original_workspace))
        .expect("inactive workspace layout state");
    assert!(!inactive.is_active_workspace);
    assert_eq!(inactive.workspace_id, original_workspace);
    assert!(reactor.query_layout_state(Some(space.get()), Some(usize::MAX)).is_none());
}

#[test]
fn config_reload_propagates_non_keybinding_changes_to_wm_controller() {
    let mut reactor = test_reactor();
    let (wm_tx, mut wm_rx) = actor::channel();
    reactor.communication_manager.wm_sender = Some(wm_tx);

    let mut updated = reactor.config.clone();
    updated.settings.focus_follows_mouse = !updated.settings.focus_follows_mouse;
    updated.settings.mouse_follows_focus = !updated.settings.mouse_follows_focus;
    updated.settings.mouse_hides_on_focus = !updated.settings.mouse_hides_on_focus;

    reactor.handle_event(Event::ConfigUpdated(updated.clone()));

    let (_, event) = wm_rx.try_recv().expect("config update should reach wm controller");
    let WmEvent::ConfigUpdated(actual) = event else {
        panic!("expected config update, got {event:?}");
    };
    assert_eq!(
        actual.settings.focus_follows_mouse,
        updated.settings.focus_follows_mouse
    );
    assert_eq!(
        actual.settings.mouse_follows_focus,
        updated.settings.mouse_follows_focus
    );
    assert_eq!(
        actual.settings.mouse_hides_on_focus,
        updated.settings.mouse_hides_on_focus
    );
}

#[test]
fn it_ignores_stale_resize_events() {
    let (mut apps, mut reactor) = test_context();
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.))],
        vec![Some(SpaceId::new(1))],
    ));

    reactor.handle_events(apps.make_app(1, make_windows(2)));
    let requests = apps.requests();
    assert!(!requests.is_empty());
    let events_1 = apps.simulate_events_for_requests(requests);

    reactor.handle_events(apps.make_app(2, make_windows(2)));
    assert!(!apps.requests().is_empty());

    for event in dbg!(events_1) {
        reactor.handle_event(event);
    }
    let requests = apps.requests();
    assert!(
        requests.is_empty(),
        "got requests when there should have been none: {requests:?}"
    );
}

#[test]
fn inventory_from_an_older_space_topology_is_discarded_and_retried() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let old_space = SpaceId::new(1);
    let new_space = SpaceId::new(59);
    let pid = 91;
    let wid = WindowId::new(pid, 1);
    let (app_tx, mut app_rx) = actor::channel();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(old_space)]));
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.stale-inventory".into()),
            localized_name: Some("Stale Inventory".into()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    reactor.request_window_inventory(pid);
    let (_, Request::RefreshWindowInventory(stale_token)) =
        app_rx.try_recv().expect("the initial inventory should be requested")
    else {
        panic!("expected a window inventory request");
    };

    reactor.handle_loop_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_loop_event(Event::WindowsDiscovered {
        pid,
        token: stale_token,
        successful: true,
        new: vec![(wid, make_window_info(screen, None, "Late Window", None))],
        known_visible: vec![wid],
    });

    assert!(
        !reactor.state.windows.contains_window(wid),
        "a reply requested for the old Space topology must not mutate window state"
    );
    assert!(!reactor.window_inventory_manager.in_flight.contains_key(&pid));
    assert!(reactor.window_inventory_manager.pending.contains(&pid));
    assert!(app_rx.try_recv().is_err());
    reactor.handle_loop_event(space_state_event(vec![screen], vec![Some(new_space)]));
    let (_, Request::RefreshWindowInventory(fresh_token)) = app_rx
        .try_recv()
        .expect("discarding a stale reply should immediately request a fresh inventory")
    else {
        panic!("expected a replacement window inventory request");
    };
    assert_ne!(fresh_token.request_id, stale_token.request_id);
    assert_ne!(fresh_token.topology_revision, stale_token.topology_revision);
    for token in [stale_token, fresh_token] {
        reactor.handle_loop_event(Event::WindowsDiscovered {
            pid,
            token,
            successful: true,
            new: vec![],
            known_visible: vec![],
        });
        assert_eq!(
            reactor.window_inventory_manager.in_flight.get(&pid),
            (token == stale_token).then_some(&fresh_token)
        );
    }
    assert!(!reactor.window_inventory_manager.pending.contains(&pid));
}

#[test]
fn it_sends_writes_when_stale_read_state_looks_same_as_written_state() {
    let (mut apps, mut reactor) = test_context();
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.))],
        vec![Some(SpaceId::new(1))],
    ));

    reactor.handle_events(apps.make_app(1, make_windows(2)));
    let events_1 = apps.simulate_events();
    let state_1 = apps.windows.clone();
    assert!(!state_1.is_empty());

    for event in events_1 {
        reactor.handle_event(event);
    }
    assert!(apps.requests().is_empty());

    reactor.handle_events(apps.make_app(2, make_windows(1)));
    let _events_2 = apps.simulate_events();

    reactor.handle_event(Event::WindowDestroyed(WindowId::new(2, 1)));
    let _events_3 = apps.simulate_events();
    let state_3 = apps.windows;

    // These should be the same, because we should have resized the first
    // two windows both at the beginning, and at the end when the third
    // window was destroyed.
    for (wid, state) in dbg!(state_1) {
        assert!(state_3.contains_key(&wid), "{wid:?} not in {state_3:#?}");
        assert_eq!(state.frame, state_3[&wid].frame);
    }
}

#[test]
fn it_manages_windows_on_enabled_spaces() {
    let (mut apps, mut reactor) = test_context();
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(SpaceId::new(1))]));

    reactor.handle_events(apps.make_app(1, make_windows(1)));

    let _events = apps.simulate_events();
    assert_eq!(
        full_screen,
        apps.windows.get(&WindowId::new(1, 1)).expect("Window was not resized").frame,
    );
}

#[test]
fn it_clears_screen_state_when_no_displays_are_reported() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    assert_eq!(1, reactor.space_state.screens.len());

    reactor.handle_event(space_state_event(vec![], vec![]));
    assert!(reactor.space_state.screens.is_empty());
    assert_eq!(reactor.raw_command_space(), None);
    assert_eq!(reactor.space_state.menu_bar_space, None);
    assert!(reactor.space_state.display_space_ids.is_empty());

    reactor.handle_event(space_state_event(vec![], vec![]));
    assert!(reactor.space_state.screens.is_empty());
    assert_eq!(reactor.raw_command_space(), None);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    assert_eq!(1, reactor.space_state.screens.len());
}

#[test]
fn workspace_command_space_follows_forwarded_space_snapshot() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let old_space = SpaceId::new(1);
    let new_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(old_space)]));
    make_active_app_with_count(&mut apps, &mut reactor, 1, 1, Some(WindowId::new(1, 1)));

    assert_eq!(reactor.workspace_command_space(), Some(old_space));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(new_space)]));

    assert_eq!(
        reactor.workspace_command_space(),
        Some(new_space),
        "workspace commands must follow the forwarded active screen space, not stale main-window space",
    );
}

#[test]
fn forwarded_active_spaces_filter_active_workspace_context() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let inactive_space = SpaceId::new(1);
    let active_space = SpaceId::new(2);

    reactor.handle_event(space_state_event_with(
        vec![left, right],
        vec![Some(inactive_space), Some(active_space)],
        |state| {
            state.active_spaces = [active_space].into_iter().collect();
            state.menu_bar_space = Some(active_space);
            state.command_space = Some(active_space);
        },
    ));

    assert!(!reactor.is_space_active(inactive_space));
    assert!(reactor.is_space_active(active_space));
    assert_eq!(
        reactor.space_state.active_spaces,
        [active_space].into_iter().collect(),
        "the stored forwarded state should reflect the authority's active-space set",
    );
}

#[test]
fn forwarded_space_snapshot_respects_default_disable_policy() {
    let mut reactor = test_reactor();
    reactor.config.settings.default_disable = true;

    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

    assert!(
        !reactor.is_space_active(space),
        "forwarded raw active spaces must still be filtered by default_disable policy"
    );
}

#[test]
fn forwarded_space_snapshot_respects_one_space_policy() {
    let mut reactor = test_reactor();
    reactor.one_space = true;

    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));

    assert!(reactor.is_space_active(space1));
    assert!(
        !reactor.is_space_active(space2),
        "forwarded raw active spaces must not bypass one_space filtering"
    );
}

#[test]
fn forwarded_space_snapshot_respects_toggled_space_activation_policy() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let other_screen = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let other_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![screen, other_screen], vec![
        Some(space),
        Some(other_space),
    ]));
    assert!(reactor.is_space_active(space));

    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::ToggleSpaceActivated,
    )));
    assert!(!reactor.is_space_active(space));

    reactor.handle_event(space_state_event(vec![screen, other_screen], vec![
        Some(space),
        Some(other_space),
    ]));

    assert!(
        !reactor.is_space_active(space),
        "forwarded raw active spaces must not re-enable a space disabled by ToggleSpaceActivated"
    );

    let displays = reactor.query_displays();
    let display = serde_json::to_value(rift_protocol::DisplayData::from(displays[0].clone()))
        .expect("serialize display query");
    assert_eq!(display["is_visible_space"], true);
    assert_eq!(display["is_active_space"], false);
    assert_eq!(display["is_active_context"], true);
    assert_eq!(display["active_space_ids"], serde_json::json!([]));
    assert_eq!(display["inactive_space_ids"], serde_json::json!([1]));
    assert!(displays[1].is_visible_space);
    assert!(displays[1].is_active_space);
    assert!(!displays[1].is_active_context);

    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::ToggleSpaceActivated,
    )));
    assert!(reactor.query_displays()[0].is_active_space);
}

/// `query displays` lists a display's desktops the way Mission Control
/// numbers them, because that is the order `space switch-to N` counts in
/// (SP-07). The snapshot also carries them sorted by id, and the merge with
/// upstream reported that list: once a desktop had been dragged or inserted
/// out of id order, an index read off `space_ids` switched to another desktop.
#[test]
fn displays_query_lists_desktops_in_mission_control_order() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let (first, second, third) = (SpaceId::new(681), SpaceId::new(1481), SpaceId::new(4));
    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(second)],
        |snapshot| {
            snapshot
                .display_space_ids
                .insert("test-display-0".into(), vec![third, first, second]);
            snapshot
                .display_space_order
                .insert("test-display-0".into(), vec![first, second, third]);
            snapshot.membership_complete = true;
        },
    ));

    let displays = reactor.query_displays();
    assert_eq!(displays[0].space_ids, vec![681, 1481, 4]);
    assert_eq!(displays[0].inactive_space_ids, vec![681, 4]);
}

/// Turning focus follows mouse on at runtime -- `config set`, or a hot reload
/// -- reaches the input tap at once. The reactor tells the tap whether
/// pointer moves are wanted, and used to ask again only when a menu or a
/// window claim changed, so a config change alone left the tap deaf to the
/// pointer (focus-warps' `focus-follows-mouse`, FO-10).
#[test]
fn turning_focus_follows_mouse_on_at_runtime_reaches_the_input_tap() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    let mut config = reactor.config.clone();
    config.settings.focus_follows_mouse = false;
    reactor.handle_event(Event::ConfigUpdated(config.clone()));
    let wanted = |rx: &mut actor::Receiver<input::Request>| {
        std::iter::from_fn(|| rx.try_recv().ok().map(|(_, request)| request))
            .filter_map(|request| match request {
                input::Request::SetFocusFollowsMouseEnabled(enabled) => Some(enabled),
                _ => None,
            })
            .last()
    };
    assert_eq!(wanted(&mut input_rx), Some(false));

    config.settings.focus_follows_mouse = true;
    reactor.handle_event(Event::ConfigUpdated(config));
    assert_eq!(
        wanted(&mut input_rx),
        Some(true),
        "the tap is told to follow the pointer"
    );
}

/// A desktop dragged to another place in Mission Control changes nothing but
/// the order, and the snapshot that reports it is otherwise a command-space
/// update. The new order is kept all the same (SP-07).
#[test]
fn a_reordered_desktop_reaches_the_displays_query() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let (a, b, c) = (SpaceId::new(1), SpaceId::new(2), SpaceId::new(3));
    let report = |reactor: &mut Reactor, order: Vec<SpaceId>| {
        reactor.handle_event(space_state_event_with(vec![screen], vec![Some(a)], |snapshot| {
            snapshot.display_space_ids.insert("test-display-0".into(), vec![a, b, c]);
            snapshot.display_space_order.insert("test-display-0".into(), order);
            snapshot.membership_complete = true;
        }));
    };
    report(&mut reactor, vec![a, b, c]);
    assert_eq!(reactor.query_displays()[0].space_ids, vec![1, 2, 3]);
    report(&mut reactor, vec![a, c, b]);
    assert_eq!(reactor.query_displays()[0].space_ids, vec![1, 3, 2]);
}

/// A desktop moved within its display brings none of the notifications the
/// spaces actor refreshes on, so no snapshot reports the new order:
/// space-workspace's `desktop-move.within-A` found `query displays` still
/// listing the old one ten seconds on, while `space switch-to N` already
/// counted the new one. The query reads the window server's order when it is
/// asked, for the desktops the snapshot gave each display (SP-07).
#[test]
fn a_desktop_moved_with_no_snapshot_after_it_reaches_the_displays_query() {
    use crate::sys::screen::{ManagedDisplaySpaces, set_managed_display_spaces_override};

    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let (a, b, c, d) = (
        SpaceId::new(1),
        SpaceId::new(2),
        SpaceId::new(3),
        SpaceId::new(4),
    );
    reactor.handle_event(space_state_event_with(vec![screen], vec![Some(a)], |snapshot| {
        snapshot.display_space_ids.insert("test-display-0".into(), vec![a, b, c]);
        snapshot.display_space_order.insert("test-display-0".into(), vec![a, b, c]);
        snapshot.membership_complete = true;
    }));
    let listing = |spaces: Vec<SpaceId>| {
        set_managed_display_spaces_override(Some(vec![ManagedDisplaySpaces {
            display_uuid: "test-display-0".into(),
            spaces,
        }]));
    };
    let reported = |reactor: &Reactor| reactor.query_displays()[0].space_ids.clone();
    let before = reported(&reactor);
    listing(vec![a, c, b]);
    let moved = reported(&reactor);
    // One made a moment ago, which no snapshot has reported yet, is not listed.
    listing(vec![a, d, c, b]);
    let made = reported(&reactor);
    // One destroyed a moment ago leaves nothing to order the rest by.
    listing(vec![a, c]);
    let destroyed = reported(&reactor);
    set_managed_display_spaces_override(None);

    assert_eq!(before, vec![1, 2, 3]);
    assert_eq!(
        moved,
        vec![1, 3, 2],
        "the order the window server lists them in now"
    );
    assert_eq!(made, vec![1, 3, 2]);
    assert_eq!(destroyed, vec![1, 2, 3], "the snapshot's order");
}

#[test]
fn gesture_routes_exclude_disabled_displays_and_clear_when_all_are_disabled() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    reactor.update_event_tap_layout_mode();
    let initial = input_rx.try_recv().unwrap().1;
    assert!(matches!(initial, input::Request::LayoutModesChanged(modes) if modes.len() == 2));

    for (space, expected) in [
        (left_space, vec![right_space]),
        (right_space, vec![]),
        (left_space, vec![left_space]),
    ] {
        reactor.space_state.command_space = Some(space);
        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::ToggleSpaceActivated,
        )));
        let modes = std::iter::from_fn(|| input_rx.try_recv().ok())
            .filter_map(|(_, request)| match request {
                input::Request::LayoutModesChanged(modes) => Some(modes),
                _ => None,
            })
            .last()
            .expect("activation changes must update gesture routing, including an empty set");
        assert_eq!(
            modes.into_iter().map(|(space, _)| space).collect::<Vec<_>>(),
            expected
        );
    }
}

#[test]
fn layout_commands_follow_active_display_space_across_active_displays() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let right = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);
    let source = WindowId::new(1, 1);
    let target_a = WindowId::new(1, 2);
    let target_b = WindowId::new(1, 3);
    let source_b = WindowId::new(1, 4);
    let windows = [
        (source, WindowServerId::new(101), left_space, left),
        (target_a, WindowServerId::new(102), right_space, right),
        (target_b, WindowServerId::new(103), right_space, right),
        (source_b, WindowServerId::new(104), left_space, left),
    ];

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));

    reactor.add_test_app(1);

    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(left_space, left.size));
    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(right_space, right.size));

    let left_workspace = reactor.test_workspace(left_space, 0);
    let right_workspace = reactor.test_workspace(right_space, 0);

    for (wid, wsid, space, frame) in windows {
        reactor.add_test_window(wid, wsid, Some(space), frame);
        let workspace = if space == left_space {
            left_workspace
        } else {
            right_workspace
        };
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    }

    // `next_window` steps through a stack and nothing else (LE-13), so the
    // command space shows one for the command to land on.
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Stack,
    });
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(right_space, target_a));

    assert_eq!(reactor.workspace_command_space(), Some(left_space));
    assert_eq!(reactor.command_context_space(), Some(left_space));
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(target_a)
    );

    reactor.handle_test_layout_command(LayoutCommand::NextWindow);

    let landed = reactor.layout_manager.layout_engine.focused_window();
    assert!(
        landed.is_some_and(|window| [source, source_b].contains(&window)),
        "non-workspace layout commands should follow the active display space"
    );
    // And there it steps through the stack, to the member it was not showing.
    reactor.handle_test_layout_command(LayoutCommand::NextWindow);
    let stepped = reactor.layout_manager.layout_engine.focused_window();
    assert!(stepped.is_some_and(|window| [source, source_b].contains(&window)));
    assert_ne!(stepped, landed, "the stack's hidden member is part of the cycle");
}

#[test]
fn workspace_commands_follow_active_display_space_across_active_displays() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let right = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);
    let source = WindowId::new(1, 1);
    let target = WindowId::new(1, 2);
    let windows = [
        (source, WindowServerId::new(201), left_space, left),
        (target, WindowServerId::new(202), right_space, right),
    ];

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));

    reactor.add_test_app(1);

    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(left_space, left.size));
    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(right_space, right.size));

    let left_workspaces = reactor.test_workspace_ids(left_space);
    let right_workspaces = reactor.test_workspace_ids(right_space);
    let left_workspace = left_workspaces[0];
    let next_left_workspace = left_workspaces[1];
    let right_workspace = right_workspaces[0];

    for (wid, wsid, space, frame) in windows {
        reactor.add_test_window(wid, wsid, Some(space), frame);
        let workspace = if space == left_space {
            left_workspace
        } else {
            right_workspace
        };
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    }

    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(right_space, target));

    assert_eq!(reactor.workspace_command_space(), Some(left_space));
    assert_eq!(reactor.command_context_space(), Some(left_space));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(right_space),
        Some(right_workspace)
    );

    reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(None));

    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(left_space),
        Some(next_left_workspace),
        "workspace commands should follow the active display space"
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(right_space),
        Some(right_workspace),
        "workspace commands should not switch the focused window's display when it is not active"
    );
}

#[test]
fn workspace_switch_arrange_is_scoped_to_its_command_space() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let right = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));

    reactor.add_test_app(1);
    let window = WindowId::new(1, 1);
    reactor.add_test_window(window, WindowServerId::new(501), Some(left_space), left);
    reactor.assign_test_window_to_active_workspace(left_space, window);
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(left_space, window));
    let before = reactor.layout_calculations.len();
    reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(None));
    assert_eq!(&reactor.layout_calculations[before..], &[left_space]);
}

#[test]
fn no_op_workspace_switch_does_not_request_arrangement() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space = SpaceId::new(1);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

    let before = reactor.layout_calculations.len();
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(usize::MAX));
    assert_eq!(reactor.layout_calculations.len(), before);
}

#[test]
fn scrolling_focus_warps_to_revealed_window() {
    for (ratio, animated, enabled) in [
        (1.0, false, true),
        (1.0, true, true),
        (0.5, false, true),
        (0.5, true, true),
        (1.0, true, false),
    ] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let focused = WindowId::new(1, 2);
        let target = WindowId::new(1, 1);
        let mut config = reactor.config.clone();
        config.settings.layout.scrolling.column_width_ratio = ratio;
        config.settings.layout.scrolling.animate = Some(animated);
        config.settings.layout.scrolling.preserve_window_sizes = false;
        reactor
            .layout_manager
            .layout_engine
            .set_layout_settings(&config.settings.layout);
        reactor.config = config;
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Scrolling,
        });
        make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(focused));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, focused));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(
            reactor.window_center_on_known_screen(target).is_none(),
            ratio == 1.0
        );
        let (animation_tx, _animation_rx) = super::animation::AnimationSender::channel();
        reactor.animation_tx = Some(animation_tx);
        reactor.config.settings.mouse_follows_focus = enabled;
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;
        let (input_tx, mut input_rx) = actor::channel();
        reactor.communication_manager.input_tx = Some(input_tx);

        reactor.handle_test_layout_command(LayoutCommand::MoveFocus(Direction::Left));

        let request = next_raise(&mut raise_rx);
        let (window, warp) = request.focus_window.unwrap();
        assert_eq!(window, target);
        let center = CGPoint::new(if ratio == 1.0 { 450.0 } else { 250.0 }, 500.0);
        let mut warps: Vec<_> = warp.into_iter().collect();
        while let Ok((_, request)) = input_rx.try_recv() {
            if let crate::actor::input::Request::Warp(point) = request {
                warps.push(point);
            }
        }
        assert_eq!(
            warps,
            if enabled { vec![center] } else { vec![] },
            "ratio={ratio}, animated={animated}, enabled={enabled}"
        );
        assert!(raise_rx.try_recv().is_err());
    }
}

#[test]
fn ordinary_focus_keeps_warp_in_raise_request() {
    for mode in [
        LayoutMode::Traditional,
        LayoutMode::Bsp,
        LayoutMode::Stack,
        LayoutMode::MasterStack,
        LayoutMode::Floating,
    ] {
        for enabled in [true, false] {
            let (mut apps, mut reactor) = test_context();
            let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
            let space = SpaceId::new(1);
            reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            make_active_app(
                &mut apps,
                &mut reactor,
                1,
                make_windows(2),
                Some(WindowId::new(1, 2)),
            );
            reactor.config.settings.mouse_follows_focus = enabled;
            let (raise_tx, mut raise_rx) = actor::channel();
            reactor.communication_manager.raise_manager_tx = raise_tx;
            let (input_tx, mut input_rx) = actor::channel();
            reactor.communication_manager.input_tx = Some(input_tx);
            let centers: HashMap<_, _> = (1..=2)
                .filter_map(|idx| {
                    let window = WindowId::new(1, idx);
                    Some((window, reactor.window_center_on_known_screen(window)?))
                })
                .collect();
            // `next_window` steps through a stack only (LE-13); the other
            // modes take an ordinary directional focus from window 2 towards
            // window 1, wherever the mode put it.
            let (from, to) = (centers[&WindowId::new(1, 2)], centers[&WindowId::new(1, 1)]);
            let direction = if (to.x - from.x).abs() >= (to.y - from.y).abs() {
                if to.x < from.x {
                    Direction::Left
                } else {
                    Direction::Right
                }
            } else if to.y < from.y {
                Direction::Up
            } else {
                Direction::Down
            };
            reactor.handle_test_layout_command(if mode == LayoutMode::Stack {
                LayoutCommand::NextWindow
            } else {
                LayoutCommand::MoveFocus(direction)
            });
            let target = reactor.layout_manager.layout_engine.focused_window().unwrap();
            assert_eq!(target, WindowId::new(1, 1), "{mode:?}: focus moved");
            let center = centers[&target];

            let request = next_raise(&mut raise_rx);
            assert_eq!(
                request.focus_window,
                Some((target, enabled.then_some(center))),
                "{mode:?}"
            );
            assert!(
                !std::iter::from_fn(|| input_rx.try_recv().ok()).any(|(_, request)| matches!(
                    request,
                    input::Request::Warp(_) | input::Request::WarpRelative { .. }
                ))
            );
            assert!(raise_rx.try_recv().is_err());
        }
    }
}

#[test]
fn cross_display_workspace_focus_keeps_relative_warp() {
    for mode in [LayoutMode::Traditional, LayoutMode::Scrolling] {
        for enabled in [true, false] {
            let (mut apps, mut reactor, _left, right) = two_displays(shared_settings());
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            apps.simulate_until_quiet(&mut reactor);
            let mut source_window = make_window(1);
            source_window.frame.origin = CGPoint::new(1100., 100.);
            make_active_app(
                &mut apps,
                &mut reactor,
                2,
                vec![source_window],
                Some(WindowId::new(2, 1)),
            );
            let source_frame =
                reactor.state.windows.window(WindowId::new(2, 1)).unwrap().frame_monotonic;
            assert!(shared_right().contains(source_frame.mid()));
            let target = WindowId::new(1, 1);
            let frame = reactor.state.windows.window(target).unwrap().frame_monotonic;
            reactor.space_state.command_space = Some(right);
            reactor.config.settings.mouse_follows_focus = enabled;
            let (input_tx, mut input_rx) = actor::channel();
            reactor.communication_manager.input_tx = Some(input_tx);
            let (raise_tx, mut raise_rx) = actor::channel();
            reactor.communication_manager.raise_manager_tx = raise_tx;
            reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));

            let warps: Vec<_> = std::iter::from_fn(|| input_rx.try_recv().ok())
                .filter_map(|(_, request)| match request {
                    input::Request::Warp(_) | input::Request::WarpRelative { .. } => Some(request),
                    _ => None,
                })
                .collect();
            assert!(
                matches!(warps.as_slice(), [input::Request::WarpRelative { from: Some(from), to }]
                if *from == source_frame && *to == frame),
                "{mode:?}, enabled={enabled}: {warps:?}"
            );
            let request = next_raise(&mut raise_rx);
            assert_eq!(request.focus_window, Some((target, None)));
            assert!(raise_rx.try_recv().is_err());
        }
    }
}

#[test]
fn only_move_node_requests_post_arrange_mouse_warp() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let focused = WindowId::new(1, 2);

    reactor.config.settings.mouse_follows_focus = true;
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(focused));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.main_window(), Some(focused));

    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Left));
    assert!(
        std::iter::from_fn(|| input_rx.try_recv().ok())
            .any(|(_, req)| matches!(req, input::Request::Warp(_)))
    );
    reactor.handle_test_layout_command(LayoutCommand::MoveFocus(Direction::Left));
    // MoveFocus at the edge has no destination and must not issue a post-arrange warp.
    assert!(
        !std::iter::from_fn(|| input_rx.try_recv().ok())
            .any(|(_, req)| matches!(req, input::Request::Warp(_)))
    );
}

#[test]
fn command_space_only_snapshot_does_not_trigger_full_space_reconcile() {
    let (mut apps, mut reactor) = test_context();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));

    apps.make_app_and_settle(&mut reactor, 1, make_windows(1));
    assert!(apps.requests().is_empty());

    let event =
        space_state_event_with(vec![left, right], vec![Some(space1), Some(space2)], |state| {
            state.menu_bar_space = Some(space2);
            state.command_space = Some(space2);
        });
    let Event::SpaceStateChanged(snapshot) = event else {
        panic!()
    };
    reactor.handle_event(Event::SpaceStateChanged(snapshot.clone()));
    let before = reactor.window_inventory_manager.in_flight.clone();
    let calculations = reactor.layout_calculations.len();
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    assert_eq!(reactor.layout_calculations.len(), calculations);
    assert_eq!(reactor.window_inventory_manager.in_flight, before);
    assert!(reactor.window_inventory_manager.pending.is_empty());

    assert_eq!(reactor.workspace_command_space(), Some(space2));
    assert!(
        apps.requests().is_empty(),
        "changing only command_space should not trigger visible-window refresh or space reconciliation"
    );
}

#[test]
fn active_display_update_only_changes_command_context() {
    let (mut apps, mut reactor) = test_context();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(1));
    assert!(apps.requests().is_empty());

    reactor.handle_event(Event::ActiveDisplayChanged {
        menu_bar_space: Some(right_space),
        command_space: Some(right_space),
    });

    assert_eq!(reactor.workspace_command_space(), Some(right_space));
    assert_eq!(reactor.space_state.menu_bar_space, Some(right_space));
    assert!(
        apps.requests().is_empty(),
        "active-display updates must not trigger window discovery"
    );
}

fn display_focus_context() -> (Reactor, SpaceId, SpaceId) {
    crate::sys::screen::TEST_ACTIVE_DISPLAY.with(|display| display.take());
    let mut reactor = test_reactor_with_workspace_count(3);
    let (left, right) = (SpaceId::new(1), SpaceId::new(2));
    let frames = [0., 1000.].map(|x| CGRect::new(CGPoint::new(x, 0.), CGSize::new(1000., 1000.)));
    reactor.handle_event(space_state_event(frames.to_vec(), vec![Some(left), Some(right)]));
    (reactor, left, right)
}

fn focus_display_command(selector: DisplaySelector) -> Event {
    Event::Command(Command::Reactor(ReactorCommand::FocusDisplay(selector)))
}

#[test]
fn focus_display_empty_target_routes_workspace_commands_and_return_direction() {
    let (mut reactor, left, right) = display_focus_context();
    let left_workspace = reactor.test_workspace(left, 0);
    let next_right_workspace = reactor.test_workspace(right, 1);
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.handle_event(focus_display_command(DisplaySelector::Direction(
        Direction::Right,
    )));
    assert_eq!(reactor.raw_command_space(), Some(right));
    assert_eq!(reactor.space_state.menu_bar_space, Some(right));
    crate::sys::screen::TEST_ACTIVE_DISPLAY.with(|display| {
        assert_eq!(display.borrow().as_deref(), Some("test-display-1"));
    });
    assert!(std::iter::from_fn(|| input_rx.try_recv().ok()).any(
        |(_, req)| matches!(req, input::Request::Warp(point) if point == CGPoint::new(1500., 500.))
    ));
    assert!(raise_rx.try_recv().is_err());
    let engine = &reactor.layout_manager.layout_engine;
    assert!(
        engine
            .workspaces()
            .windows_in_active_workspace(&reactor.state.windows, right)
            .is_empty()
    );
    assert_eq!(engine.focused_window(), None);
    reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(Some(false)));
    let engine = &reactor.layout_manager.layout_engine;
    assert_eq!(engine.workspaces().active_workspace(left), Some(left_workspace));
    assert_eq!(
        engine.workspaces().active_workspace(right),
        Some(next_right_workspace)
    );
    // Resolve the return direction without an intervening native notification.
    reactor.handle_event(focus_display_command(DisplaySelector::Direction(
        Direction::Left,
    )));
    assert_eq!(reactor.raw_command_space(), Some(left));
}

#[test]
fn focus_display_with_window_preserves_selection_raise_and_cursor() {
    for remember_focus in [false, true] {
        let (mut reactor, left, right) = display_focus_context();
        reactor.space_state.screens[1].frame.origin = CGPoint::new(0., 1000.);
        reactor.add_test_app(1);
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        let window = WindowId::new(1, 1);
        let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(400., 300.));
        reactor.add_test_window(window, WindowServerId::new(101), Some(left), frame);
        let workspace = reactor.test_workspace(left, 0);
        assert!(reactor.assign_test_window_to_workspace(left, window, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(left, window));
        reactor.layout_manager.layout_engine.commit_workspace_focus(
            &mut reactor.state.windows,
            left,
            remember_focus.then_some(window),
        );
        let center = reactor.state.windows.window(window).unwrap().frame_monotonic.mid();
        reactor.handle_event(focus_display_command(DisplaySelector::Direction(
            Direction::Down,
        )));
        let (input_tx, mut input_rx) = actor::channel();
        reactor.communication_manager.input_tx = Some(input_tx);
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;
        reactor.handle_event(focus_display_command(DisplaySelector::Direction(Direction::Up)));
        assert_eq!(reactor.raw_command_space(), Some(left));
        assert!(
            std::iter::from_fn(|| input_rx.try_recv().ok())
                .any(|(_, req)| matches!(req, input::Request::Warp(point) if point == center))
        );
        assert!(matches!(
            raise_rx.try_recv().unwrap().1,
            raise_manager::Event::RaiseRequest(RaiseRequest {
                focus_window: Some((wid, _)), focus_quiet: Quiet::Yes, ..
            }) if wid == window
        ));
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(window)
        );
        reactor.handle_event(focus_display_command(DisplaySelector::Direction(
            Direction::Down,
        )));
        assert_eq!(reactor.raw_command_space(), Some(right));
        reactor.handle_event(Event::WindowServerFocusChanged(window, left));
        assert_eq!(reactor.raw_command_space(), Some(left));
        assert_eq!(reactor.main_window(), Some(window));
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(window)
        );
        reactor.space_state.command_space = Some(right);
        reactor.handle_loop_event(Event::MouseMoved(WindowServerId::new(101)));
        assert_eq!(reactor.raw_command_space(), Some(left));
    }
}

#[test]
fn focus_display_invalid_or_inactive_target_preserves_context() {
    let (mut reactor, left, right) = display_focus_context();
    reactor.handle_event(focus_display_command(DisplaySelector::Index(99)));
    assert_eq!(reactor.raw_command_space(), Some(left));
    reactor.space_state.active_spaces.remove(&right);
    reactor.active_spaces.remove(&right);
    reactor.handle_event(focus_display_command(DisplaySelector::Direction(
        Direction::Right,
    )));
    assert_eq!(reactor.raw_command_space(), Some(left));
    crate::sys::screen::TEST_ACTIVE_DISPLAY.with(|display| assert!(display.borrow().is_none()));
}

#[test]
fn passive_command_space_change_does_not_override_clicked_window_focus() {
    let (mut apps, mut reactor) = test_context();
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;

    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space),
        Some(right_space),
    ]));

    let mut windows = make_windows(2);
    windows[1].frame.origin = CGPoint::new(1100., 100.);
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_events(apps.make_app_with_opts(
        1,
        windows,
        Some(WindowId::new(1, 1)),
        true,
        true,
    ));
    apps.simulate_until_quiet(&mut reactor);

    let old_focus = WindowId::new(1, 1);
    let destination_focus = WindowId::new(1, 2);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(right_space, destination_focus));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(left_space, old_focus));
    while raise_manager_rx.try_recv().is_ok() {}

    reactor.handle_event(space_state_event_with(
        vec![left, right],
        vec![Some(left_space), Some(right_space)],
        |state| {
            state.menu_bar_space = Some(right_space);
            state.command_space = Some(right_space);
        },
    ));

    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(old_focus),
        "a passive display snapshot must leave focus ownership to the AX click event"
    );
    assert!(
        raise_manager_rx.try_recv().is_err(),
        "a passive active-display change must not raise the workspace's stale selection"
    );

    reactor.handle_event(Event::ApplicationMainWindowChanged(
        1,
        Some(destination_focus),
        Quiet::No,
    ));
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(destination_focus),
        "the subsequent AX focus event should select the window that activated the display"
    );
}

#[test]
fn discovery_does_not_replay_another_apps_global_main_window() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_events(apps.make_app_with_opts(
        1,
        make_windows(1),
        Some(WindowId::new(1, 1)),
        true,
        true,
    ));
    reactor.handle_events(apps.make_app_with_opts(2, make_windows(1), None, false, true));
    apps.simulate_until_quiet(&mut reactor);

    let app_two_window = WindowId::new(2, 1);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, app_two_window));
    let info = reactor
        .state
        .windows
        .window(app_two_window)
        .expect("app two window should be tracked")
        .info
        .clone();

    reactor.discover_test_windows(2, vec![(app_two_window, info)], vec![app_two_window]);

    assert_eq!(reactor.main_window(), Some(WindowId::new(1, 1)));
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(app_two_window),
        "app-scoped discovery must not replay another app's global main window"
    );
}

#[test]
fn discovery_with_new_window_does_not_replay_old_focus() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let old = WindowId::new(1, 1);
    let current = WindowId::new(2, 1);
    let new = WindowId::new(1, 2);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_events(apps.make_app(1, make_windows(1)));
    reactor.handle_events(apps.make_app(2, make_windows(1)));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, current));

    reactor.discover_test_windows(
        1,
        vec![(new, make_window_info(screen, None, "New window", None))],
        vec![old, new],
    );
    assert_ne!(reactor.layout_manager.layout_engine.focused_window(), Some(old));

    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, current));
    reactor.discover_test_windows(1, vec![], vec![old, new]);
    assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(old));

    let newest = WindowId::new(1, 3);
    let newest_wsid = WindowServerId::new(10_003);
    reactor.state.windows.track_window_server_info(WindowServerInfo {
        id: newest_wsid,
        pid: 1,
        layer: 0,
        frame: screen,
        min_frame: CGSize::ZERO,
        max_frame: CGSize::ZERO,
    });
    reactor.mark_test_window_visible_in_space(newest_wsid, space);
    reactor.handle_event(Event::ApplicationMainWindowChanged(1, Some(newest), Quiet::No));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, current));
    reactor.discover_test_windows(
        1,
        vec![(
            newest,
            make_window_info(screen, Some(newest_wsid), "Newest window", None),
        )],
        vec![old, new, newest],
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(newest)
    );
}

#[test]
fn forwarded_space_state_updates_fullscreen_spaces() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());

    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(user_space)],
        |state| {
            state.fullscreen_spaces.insert(fullscreen_space);
        },
    ));

    assert!(reactor.space_state.fullscreen_spaces.contains(&fullscreen_space));
}

#[test]
fn queries_prefer_authoritative_active_space_over_stale_command_space() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space1)]));
    reactor.handle_test_workspace_command(space1, &LayoutCommand::SwitchToWorkspace(0));
    reactor.handle_test_workspace_command(space2, &LayoutCommand::SwitchToWorkspace(1));

    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(space2)],
        |state| state.command_space = Some(space1),
    ));

    assert_eq!(
        reactor.query_active_workspace(None),
        reactor.layout_manager.layout_engine.workspaces().active_workspace(space2),
        "default queries must follow authoritative active space state, not stale command_space"
    );
}

#[test]
fn menu_bar_update_groups_visible_displays_and_keeps_command_topology_scoped() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![right, left, left], vec![
        Some(space2),
        Some(space1),
        None,
    ]));
    reactor.handle_test_workspace_command(space1, &LayoutCommand::SwitchToWorkspace(0));
    reactor.handle_test_workspace_command(space2, &LayoutCommand::SwitchToWorkspace(1));
    let (tx, mut rx) = crate::actor::channel();
    reactor.menu_manager.menu_tx = Some(tx);

    for context in [space1, space2] {
        reactor.space_state.menu_bar_space = Some(context);
        reactor.maybe_send_menu_update();
        let (_, menu_bar::Event::Update(update)) = rx.try_recv().unwrap() else {
            panic!("expected menu update")
        };
        assert_eq!(
            update.displays.iter().map(|display| display.space).collect::<Vec<_>>(),
            [space1, space2]
        );
        assert_eq!(
            update.displays[0].workspaces.iter().position(|ws| ws.is_active),
            Some(0)
        );
        assert_eq!(
            update.displays[1].workspaces.iter().position(|ws| ws.is_active),
            Some(1)
        );
        let expected = reactor.query_workspaces(Some(context));
        assert_eq!(
            update
                .context_workspaces()
                .iter()
                .map(|ws| (&ws.id, ws.index))
                .collect::<Vec<_>>(),
            expected.iter().map(|ws| (&ws.id, ws.index)).collect::<Vec<_>>()
        );
    }
    reactor.space_state.screens.retain(|screen| screen.space == Some(space1));
    reactor.maybe_send_menu_update();
    let (_, menu_bar::Event::Update(update)) = rx.try_recv().unwrap() else {
        panic!("expected menu update")
    };
    assert_eq!(update.displays.len(), 1);
    assert!(update.displays[0].is_active_context);
    reactor.space_state.screens.clear();
    reactor.maybe_send_menu_update();
    let (_, menu_bar::Event::Update(update)) = rx.try_recv().unwrap() else {
        panic!("expected menu update")
    };
    assert!(update.displays.is_empty());
}

#[test]
fn menu_bar_space_prefers_active_menu_bar_display_space() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));

    assert_eq!(reactor.test_default_query_space(), Some(space1));
    assert_eq!(
        reactor.test_resolve_menu_bar_space_with_preferred(Some(space2)),
        Some(space2),
        "menubar updates should follow the display currently hosting the menu bar"
    );
}

#[test]
fn menu_bar_space_falls_back_when_preferred_space_is_not_visible() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let visible_space = SpaceId::new(1);
    let hidden_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(visible_space)]));

    assert_eq!(
        reactor.test_resolve_menu_bar_space_with_preferred(Some(hidden_space)),
        Some(visible_space),
        "menubar updates should fall back to the normal active context if the preferred menubar space is unavailable"
    );
}

#[test]
fn workspace_queries_are_isolated_per_macos_space() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));

    reactor.handle_test_workspace_command(space1, &LayoutCommand::SwitchToWorkspace(0));
    reactor.handle_test_workspace_command(space2, &LayoutCommand::SwitchToWorkspace(1));

    let space1_workspaces = reactor.query_workspaces(Some(space1));
    let space2_workspaces = reactor.query_workspaces(Some(space2));

    assert_eq!(space1_workspaces.iter().filter(|ws| ws.is_active).count(), 1);
    assert_eq!(space2_workspaces.iter().filter(|ws| ws.is_active).count(), 1);
    assert_ne!(
        space1_workspaces.iter().position(|ws| ws.is_active),
        space2_workspaces.iter().position(|ws| ws.is_active),
        "each macOS space must retain its own active virtual workspace state",
    );

    reactor.handle_event(space_state_event(vec![left], vec![Some(space2)]));

    let default_workspaces = reactor.query_workspaces(None);
    assert_eq!(
        default_workspaces.iter().position(|ws| ws.is_active),
        space2_workspaces.iter().position(|ws| ws.is_active),
        "default workspace queries must reflect the currently active macOS space",
    );
}

#[test]
fn best_space_prefers_authoritative_window_server_space_over_geometry() {
    let mut reactor = test_reactor();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(11);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space2)]));
    reactor.insert_test_window(wid, wsid, Some(space1), frame, true);

    // The synthetic ID can collide with a real desktop window in unsandboxed tests.
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space1.get()]));
    let resolved = reactor.best_space_for_window_id(wid);
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    assert_eq!(resolved, Some(space1));
}

#[test]
fn user_space_window_server_events_preserve_hidden_window_state() {
    let mut reactor = test_reactor();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(21);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space1)]));
    reactor.insert_test_window(wid, wsid, Some(space1), frame, true);

    // Keep this synthetic ID independent of the desktop's real WindowServer ID 21.
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space1.get()]));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(true));
    window_server_destroyed(&mut reactor, wsid, space1, SpaceEventKind::User);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_spaces_override(wsid, None);

    assert!(reactor.state.windows.contains_window(wid));
    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space1));
    assert!(!reactor.state.windows.is_window_visible(wsid));
}

#[test]
fn user_space_window_server_destroyed_removes_window_when_window_server_is_gone() {
    let mut reactor = test_reactor();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(22);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space1)]));
    reactor.insert_test_window(wid, wsid, Some(space1), frame, true);
    reactor.state.windows.mark_window_visible(wsid);

    // Supply the absent window's native observations explicitly: synthetic ID 22
    // can belong to a real desktop window with a different space or suitability.
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_native_departure(
            changes,
            wsid,
            space1,
            SpaceEventKind::User,
            topology_workflow::WindowServerDestroyedObservations {
                resolved_space: None,

                ordered_in: Some(false),
                suitable: Some(false),
            },
        )
    });

    assert!(!reactor.state.windows.contains_window(wid));
    assert_eq!(reactor.state.windows.tracked_window_id(wsid), None);
    assert_eq!(reactor.assigned_space_for_window_id(wid), None);
}

/// Builds a reactor with `space1` active on a screen and a single tiled window
/// (`wid`/`wsid`) assigned to `space1`. `space2` exists with workspaces so it can
/// be a reassignment target. Returns the pieces the `appeared` tests need.
fn reactor_with_window_on_space1() -> (Reactor, WindowId, WindowServerId, SpaceId, SpaceId, CGRect)
{
    let mut reactor = test_reactor();
    let pid = 1;
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new(101);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space1)]));

    reactor.add_test_app(pid);

    let space1_workspace = reactor.test_workspace(space1, 0);
    let _ = reactor.test_workspace_ids(space2);

    reactor.add_test_window(wid, wsid, Some(space1), frame);

    assert!(reactor.assign_test_window_to_workspace(space1, wid, space1_workspace));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));

    (reactor, wid, wsid, space1, space2, frame)
}

fn reactor_with_window_moved_to_space2()
-> (Reactor, WindowId, WindowServerId, SpaceId, SpaceId, CGRect) {
    let mut reactor = test_reactor();
    let pid = 1;
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let screen2 = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let moved_frame = CGRect::new(CGPoint::new(1600., 100.), CGSize::new(800., 600.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new(111);

    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(space1),
        Some(space2),
    ]));

    reactor.add_test_app(pid);

    let space1_workspace = reactor.test_workspace(space1, 0);
    let space2_workspace = reactor.test_workspace(space2, 0);

    reactor.add_test_window(wid, wsid, Some(space2), moved_frame);

    assert!(reactor.assign_test_window_to_workspace(space1, wid, space1_workspace));
    assert!(reactor.assign_test_window_to_workspace(space2, wid, space2_workspace));
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, moved_frame);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));

    (reactor, wid, wsid, space1, space2, moved_frame)
}

fn reactor_with_window_on_space1_two_displays() -> (
    Reactor,
    WindowId,
    WindowServerId,
    SpaceId,
    SpaceId,
    CGRect,
    CGRect,
) {
    let mut reactor = test_reactor();
    let pid = 1;
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let screen2 = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let initial_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new(121);

    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(space1),
        Some(space2),
    ]));

    reactor.add_test_app(pid);

    let space1_workspace = reactor.test_workspace(space1, 0);
    let _ = reactor.test_workspace_ids(space2);

    reactor.add_test_window(wid, wsid, Some(space1), initial_frame);

    assert!(reactor.assign_test_window_to_workspace(space1, wid, space1_workspace));

    (reactor, wid, wsid, space1, space2, initial_frame, screen2)
}

fn reactor_with_floating_window() -> (Reactor, WindowId, SpaceId, CGRect, CGRect) {
    let (mut reactor, wid, _wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space1, wid));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));

    let workspace = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .active_workspace(space1)
        .expect("workspace");
    let floating_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(400., 300.));
    if let Some(w) = reactor.state.windows.window_mut(wid) {
        w.frame_monotonic = floating_frame;
    }
    reactor
        .layout_manager
        .layout_engine
        .store_floating_position(workspace, wid, floating_frame);

    (reactor, wid, space1, screen, floating_frame)
}

fn window_server_appeared(
    reactor: &mut Reactor,
    wsid: WindowServerId,
    space: SpaceId,
    kind: SpaceEventKind,
) {
    reactor.handle_event(Event::WindowServerAppeared(wsid, space, kind));
}

fn window_server_destroyed(
    reactor: &mut Reactor,
    wsid: WindowServerId,
    space: SpaceId,
    kind: SpaceEventKind,
) {
    reactor.handle_event(Event::WindowServerDestroyed(wsid, space, kind));
}

#[test]
fn appeared_waits_for_snapshot_before_reassigning_window_without_pending_rift_move() {
    let (mut reactor, wid, wsid, space1, space2, _frame) = reactor_with_window_on_space1();

    let (spaces_tx, mut spaces_rx) = actor::channel();
    let (wm_tx, _wm_rx) = actor::channel();
    reactor.handle_event(Event::RegisterSenders {
        wm: wm_tx,
        spaces: spaces_tx,
        topology_guard: Default::default(),
    });
    // Native presence requests a snapshot; only that snapshot commits ownership.
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));

    window_server_appeared(&mut reactor, wsid, space2, SpaceEventKind::User);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    assert!(matches!(
        spaces_rx.try_recv().unwrap().1,
        crate::actor::spaces::Event::ReconcileWindowSpaces
    ));
    reactor.handle_event(space_state_event_with(
        vec![_frame],
        vec![Some(space2)],
        |snapshot| {
            snapshot.membership_complete = true;
            snapshot.active_window_spaces.insert(wsid, space2);
        },
    ));

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "window without an in-flight Rift move must follow a genuine external space change"
    );
}

#[test]
fn geometry_cross_display_frame_change_waits_for_authoritative_membership() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    let moved_frame = CGRect::new(
        CGPoint::new(screen2.origin.x + 100., 100.),
        CGSize::new(800., 600.),
    );

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved_frame,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    let mut snapshot = forwarded_space_state(reactor.space_state.screens.clone());
    snapshot.membership_complete = true;
    snapshot.active_window_spaces.insert(wsid, space2);
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "geometry-only cross-display move should update workspace ownership"
    );
    assert_eq!(
        reactor.state.windows.window_server_space(wsid),
        Some(space2),
        "geometry-only cross-display move should update authoritative server space"
    );
}

#[test]
fn failed_frame_write_retries_full_geometry_on_next_arrange() {
    use crate::actor::app::FrameMode;

    for animate in [false, true] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let wid = WindowId::new(1, 1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, wid.pid, make_windows(1));
        let target = CGRect::new(CGPoint::new(20., 20.), CGSize::new(620., 500.));
        let layout = [(wid, target)];
        assert!({
            let bounds = super::animation::scrolling_bounds(&reactor, space);
            super::animation::AnimationManager::apply_layout(
                &mut reactor,
                space,
                &layout,
                Presentation::Instant,
                None,
                bounds,
            )
        });
        let txid = reactor
            .transaction_manager
            .get_last_sent_txid(reactor.test_window_server_id(wid));
        apps.requests();

        reactor.handle_event(Event::WindowFrameWriteFailed(wid, txid));
        assert!(
            apps.requests().is_empty(),
            "failure must not immediately schedule another AX write"
        );

        let arrange = |reactor: &mut Reactor| {
            if animate {
                {
                    let bounds = super::animation::scrolling_bounds(reactor, space);
                    super::animation::AnimationManager::apply_layout(
                        reactor,
                        space,
                        &layout,
                        Presentation::Animated,
                        None,
                        bounds,
                    )
                }
            } else {
                {
                    let bounds = super::animation::scrolling_bounds(reactor, space);
                    super::animation::AnimationManager::apply_layout(
                        reactor,
                        space,
                        &layout,
                        Presentation::WorkspaceSwitch,
                        None,
                        bounds,
                    )
                }
            }
        };
        assert!(arrange(&mut reactor));
        assert!(apps.requests().iter().any(|request| matches!(
            request,
            Request::SetWindowFrames(frames, retry, FrameMode::Full, ..)
                if frames == &layout && *retry != txid
        )));
        reactor.handle_event(Event::WindowFrameWriteFailed(wid, txid));
        assert!(
            !arrange(&mut reactor),
            "a stale failure must not invalidate the replacement"
        );
    }
}

#[test]
fn accepted_frame_settles_the_write_without_retrying_an_adjusted_size() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, wid.pid, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    let arrange = |reactor: &mut Reactor, target| {
        let bounds = super::animation::scrolling_bounds(reactor, space);
        super::animation::AnimationManager::apply_layout(
            reactor,
            space,
            &[(wid, target)],
            Presentation::Instant,
            None,
            bounds,
        )
    };
    let target = CGRect::new(CGPoint::new(20., 20.), CGSize::new(620., 500.));
    let accepted = CGRect::new(target.origin, CGSize::new(700., 500.));
    assert!(arrange(&mut reactor, target));
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    apps.requests();

    let readback = |frame, txid| {
        Event::WindowFrameChanged(wid, frame, Some(txid), Requested(true), Some(MouseState::Up))
    };
    reactor.handle_event(readback(accepted, txid));
    // Retargeted from upstream, which settles the write and never asks again:
    // a first answer larger than asked is asked again at once, because an
    // app still catching up answers exactly like one refusing (LE-05; the
    // refusal tests pin what is learnt from the second answer).
    let second = reactor.transaction_manager.get_last_sent_txid(wsid);
    assert_ne!(second, txid, "a larger answer is asked again");
    assert!(reactor.transaction_manager.get_target_frame(wsid).is_some());
    apps.requests();
    let mut new_target = target;
    new_target.origin.x += 100.;
    assert!(arrange(&mut reactor, new_target));
    let newer = reactor.transaction_manager.get_last_sent_txid(wsid);
    reactor.handle_event(readback(accepted, txid));
    assert_eq!(
        reactor.transaction_manager.get_target_frame(wsid),
        Some(new_target)
    );
    reactor.handle_event(readback(new_target, newer));
    assert_eq!(
        reactor.state.windows.window(wid).unwrap().frame_monotonic,
        new_target
    );
    assert_eq!(reactor.transaction_manager.get_target_frame(wsid), None);
}

#[test]
fn genuine_external_frame_changes_invalidate_layout() {
    let (mut reactor, wid, _wsid, _space1, _space2, frame) = reactor_with_window_on_space1();
    let moved_frame = CGRect::new(
        CGPoint::new(frame.origin.x + 40.0, frame.origin.y + 25.0),
        frame.size,
    );

    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved_frame,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));
    assert_eq!(reactor.layout_calculations.len() - before, 1);
}

#[test]
fn native_transfer_precedes_ordinary_frames_in_either_display_order() {
    let frames = [
        CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.)),
        CGRect::new(CGPoint::new(1000., -800.), CGSize::new(1900., 800.)),
        CGRect::new(CGPoint::new(2900., 0.), CGSize::new(800., 900.)),
    ];
    let spaces = [1, 2, 3].map(SpaceId::new);
    let moved = WindowId::new(1, 1);
    // Keep the vertically offset destination from the direct-tile regression.
    let expected = [
        (moved, frames[1]),
        (WindowId::new(1, 2), frames[0]),
        (WindowId::new(1, 3), frames[2]),
    ];
    for (count, reverse, force) in [
        (2, false, false),
        (2, false, true),
        (2, true, true),
        (3, false, true),
        (3, true, true),
    ] {
        let (mut apps, mut reactor) = test_context();
        reactor.handle_event(space_state_event(
            frames[..count].to_vec(),
            spaces[..count].iter().copied().map(Some).collect(),
        ));
        let mut windows = make_windows(count);
        if let Some(third) = windows.get_mut(2) {
            third.frame.origin = frames[2].origin;
        }
        apps.make_app_and_settle(&mut reactor, 1, windows);
        if reverse {
            reactor.space_state.screens.reverse();
        }
        reactor.layout_calculations.clear();
        let event = Event::Command(Command::Reactor(ReactorCommand::MoveWindowToDisplay {
            selector: DisplaySelector::Index(1),
            window_id: Some(moved.idx.get()),
        }));
        if force {
            reactor.commit_test(|reactor, changes| {
                reactor.dispatch(event, changes).unwrap();
                for &space in &spaces[1..count] {
                    changes.arrange(Some(space), Presentation::Force);
                }
            });
        } else {
            reactor.handle_event(event);
        }

        reactor.layout_calculations.sort_unstable();
        assert_eq!(reactor.layout_calculations, spaces[..count]);
        let mut writes = frame_writes(&mut apps);
        assert_eq!(writes.first(), Some(&expected[0]));
        writes[1..].sort_unstable_by_key(|&(window, _)| window);
        assert_eq!(writes, expected[..count]);
    }
}

#[test]
fn scrolling_display_transfer_ignores_intermediate_native_width() {
    let (mut apps, mut reactor, a, b) = two_displays(Default::default());
    let window = WindowId::new(1, 1);
    let mut config = reactor.config.clone();
    config.settings.layout.scrolling.column_width_ratio = 0.5;
    config.settings.layout.scrolling.preserve_window_sizes = false;
    reactor
        .layout_manager
        .layout_engine
        .set_layout_settings(&config.settings.layout);
    reactor.config = config;
    for space in [b, a] {
        reactor.space_state.command_space = Some(space);
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Scrolling,
        });
    }
    apps.simulate_until_quiet(&mut reactor);
    let original_width = apps.windows[&window].frame.size.width;

    for index in [1, 0] {
        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::MoveWindowToDisplay {
                selector: DisplaySelector::Index(index),
                window_id: Some(1),
            },
        )));
        apps.simulate_until_quiet(&mut reactor);
        let expected = apps.windows[&window].frame;
        // A late AX frame can retain a source/clamped width after landing.
        let intermediate = CGRect::new(
            expected.origin,
            CGSize::new(expected.size.width * 0.8, expected.size.height),
        );
        apps.windows.get_mut(&window).unwrap().frame = intermediate;
        reactor.handle_event(Event::WindowFrameChanged(
            window,
            intermediate,
            None,
            Requested(false),
            Some(MouseState::Up),
        ));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(apps.windows[&window].frame.size.width, expected.size.width);
    }
    assert_eq!(apps.windows[&window].frame.size.width, original_width);
}

#[test]
fn native_frame_changes_only_resize_layout_during_user_drag() {
    for mouse in [MouseState::Up, MouseState::Down] {
        let (mut reactor, wid, _wsid, _space1, _space2, frame) = reactor_with_window_on_space1();
        let resized = CGRect::new(
            frame.origin,
            CGSize::new(frame.size.width + 80.0, frame.size.height + 40.0),
        );

        let before = reactor.layout_calculations.len();
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            resized,
            None,
            Requested(false),
            Some(mouse),
        ));
        assert_eq!(reactor.is_in_drag(), mouse == MouseState::Down);
        assert_eq!(
            reactor.layout_calculations.len() - before,
            usize::from(mouse == MouseState::Up)
        );
    }
}

#[test]
fn untracked_tiled_motion_reconciles_before_mouse_release() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let wid = WindowId::new(1, 1);
    let expected = apps.windows[&wid].frame;

    for mouse_state in [MouseState::Up, MouseState::Down] {
        for frame in [
            CGRect::new(
                CGPoint::new(expected.origin.x + 40., expected.origin.y),
                expected.size,
            ),
            CGRect::new(
                expected.origin,
                CGSize::new(expected.size.width + 40., expected.size.height),
            ),
        ] {
            apps.windows.get_mut(&wid).unwrap().frame = frame;
            let (tx, _rx) = actor::channel();
            reactor.communication_manager.events_tx = Some(tx);
            window_server::set_cursor_location_override(Some(CGPoint::new(-1000., -1000.)));
            reactor.handle_event(Event::WindowFrameChanged(
                wid,
                frame,
                None,
                Requested(false),
                Some(mouse_state),
            ));
            window_server::set_cursor_location_override(None);
            reactor.communication_manager.events_tx = None;
            assert!(!reactor.is_in_drag());
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(apps.windows[&wid].frame, expected);

            let before = reactor.layout_calculations.len();
            reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
            assert_eq!(reactor.layout_calculations.len(), before);
        }
    }
}

/// A quick title-bar drag: the window's first reports come with the
/// pointer already past the 12 pt a drag is begun by, because the window
/// trails it. The tile is not put back under the pointer then; it is arranged
/// at the release. With the pointer nowhere near, upstream's immediate
/// reconcile stands (`untracked_tiled_motion_reconciles_before_mouse_release`).
#[test]
fn a_tile_the_pointer_is_dragging_is_not_written_back_before_the_drag_is_seen() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let wid = WindowId::new(1, 1);
    let expected = apps.windows[&wid].frame;
    let moved = CGRect::new(
        CGPoint::new(expected.origin.x + 5., expected.origin.y + 4.),
        expected.size,
    );
    apps.windows.get_mut(&wid).unwrap().frame = moved;
    let (tx, _rx) = actor::channel();
    reactor.communication_manager.events_tx = Some(tx);
    // 24 pt above the window's top edge: outside the 12 pt, within the lag.
    window_server::set_cursor_location_override(Some(CGPoint::new(
        moved.origin.x + 200.,
        moved.origin.y - 24.,
    )));
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved,
        None,
        Requested(false),
        Some(MouseState::Down),
    ));
    window_server::set_cursor_location_override(None);
    reactor.communication_manager.events_tx = None;
    assert!(!reactor.is_in_drag());
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(
        apps.windows[&wid].frame, moved,
        "written back while the button was down"
    );

    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(apps.windows[&wid].frame, expected, "not put back at the release");
}

#[test]
fn crossing_native_spaces_reconciles_membership_with_one_arrange_pass() {
    let (mut reactor, wid, wsid, space1, space2, frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    let moved = CGRect::new(
        CGPoint::new(screen2.origin.x + 100.0, frame.origin.y),
        frame.size,
    );

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    let mut snapshot = forwarded_space_state(reactor.space_state.screens.clone());
    snapshot.membership_complete = true;
    snapshot.active_window_spaces.insert(wsid, space2);
    let before = reactor.layout_calculations.len();
    window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    window_server::set_window_spaces_override(wsid, None);
    assert_eq!(&reactor.layout_calculations[before..], &[space1, space2]);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
}

#[test]
fn unmanageable_window_crossing_spaces_is_not_reinserted_into_layout() {
    let mut reactor = test_reactor();
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 800.));
    let screen2 = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 800.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(101);
    let initial_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(500., 400.));
    let moved_frame = CGRect::new(CGPoint::new(1100., 100.), CGSize::new(500., 400.));

    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(space1),
        Some(space2),
    ]));
    reactor.add_test_window_with_manageability(wid, wsid, Some(space1), initial_frame, false);

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved_frame,
        None,
        Requested(false),
        Some(crate::sys::event::MouseState::Up),
    ));

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(wid), None);
    assert!(!has_window_in_layout(&mut reactor, space2, screen2, wid));
}

#[test]
fn restoring_minimized_window_retiles_survivor_without_focus_change() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let frame = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![frame], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, 2, make_windows(2));
    let restored = WindowId::new(2, 1);
    let survivor = WindowId::new(2, 2);
    let original = apps.windows[&survivor].frame;
    reactor.handle_event(Event::WindowMinimized(restored));
    // Apply only frame writes: the simulated app inventory has no minimized state.
    let requests = apps.requests();
    let writes = requests
        .into_iter()
        .filter(|request| matches!(request, Request::SetWindowFrames(..)))
        .collect();
    let events = apps.simulate_events_for_requests(writes);
    reactor.handle_events(events);
    let expanded = apps.windows[&survivor].frame;
    assert!(expanded.size.width > original.size.width);
    apps.requests();

    // The log shows inventory can reconcile restoration before the AX notification.
    let mut info = reactor.state.windows.window(restored).unwrap().info.clone();
    info.is_minimized = false;
    reactor.discover_test_windows(restored.pid, vec![(restored, info)], vec![restored, survivor]);
    let requests = apps.requests();
    assert!(requests.iter().any(|request| matches!(request,
        Request::SetWindowFrames(frames, ..)
            if frames.iter().any(|(wid, frame)| *wid == survivor && frame.size.width < expanded.size.width)
    )), "restoration must write the survivor's tiled frame without a focus event");
}

#[test]
fn deminiaturize_refreshes_stale_snapshot_without_activation() {
    let (mut reactor, wid, _wsid, space, _other, frame) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    reactor.handle_event(Event::WindowMinimized(wid));
    let mut restored_info = reactor.state.windows.window(wid).unwrap().info.clone();
    restored_info.is_minimized = false;
    // Some apps expose a nonstandard AX snapshot while minimized.
    reactor.state.windows.window_mut(wid).unwrap().info.is_standard = false;

    reactor.handle_event(Event::WindowDeminiaturized(wid));
    reactor.commit_test(|reactor, changes| {
        reactor.on_windows_discovered_with_app_info(
            changes,
            wid.pid,
            vec![(wid, restored_info)],
            vec![wid],
            None,
        )
    });
    assert!(has_window_in_layout(&mut reactor, space, frame, wid));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space));
}

#[test]
fn events_that_change_no_managed_layout_do_not_arrange() {
    let (mut reactor, wid, wsid, _space1, _space2, frame) = reactor_with_window_on_space1();
    let at = |dx| {
        CGRect::new(
            CGPoint::new(frame.origin.x + dx, frame.origin.y + 25.0),
            frame.size,
        )
    };
    let moved = |wid, frame, txid, requested| {
        Event::WindowFrameChanged(wid, frame, txid, Requested(requested), Some(MouseState::Up))
    };
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, at(40.0));
    // Acknowledged, unchanged, and explicitly requested frames.
    for event in [
        moved(wid, at(40.0), Some(txid), true),
        moved(wid, at(40.0), None, false),
        moved(wid, at(50.0), None, true),
    ] {
        let before = reactor.layout_calculations.len();
        reactor.handle_event(event);
        assert_eq!(reactor.layout_calculations.len(), before);
    }

    // A stale transaction while a newer target is pending, duplicate minimize
    // edges, and events for unknown windows.
    let current = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, current, at(40.0));
    let unknown = WindowId::new(wid.pid + 100, wid.idx.get());
    for (case, (event, checked)) in [
        (moved(wid, at(60.0), Some(current.next()), false), true),
        (Event::WindowMinimized(wid), false),
        (Event::WindowMinimized(wid), true),
        (Event::WindowDeminiaturized(wid), false),
        (Event::WindowDeminiaturized(wid), true),
        (Event::WindowMinimized(unknown), true),
        (Event::WindowDeminiaturized(unknown), true),
        (moved(unknown, CGRect::default(), None, false), true),
    ]
    .into_iter()
    .enumerate()
    {
        let before = reactor.layout_calculations.len();
        reactor.handle_event(event);
        assert!(
            !checked || reactor.layout_calculations.len() == before,
            "case {case}"
        );
    }

    // Windows rejected by admission keep lifecycle notifications only.
    let popup = WindowId::new(wid.pid, 2);
    let mut info = make_window(2);
    (info.is_standard, info.is_root) = (false, false);
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::WindowCreated(popup, info, None, None));
    reactor.handle_event(Event::WindowDestroyed(popup));
    reactor.transaction_manager.clear_target_for_window(wsid);
    reactor.set_active_spaces(&[]);
    reactor.handle_event(moved(wid, at(70.0), None, false));
    assert_eq!(reactor.layout_calculations.len(), before);
}

#[test]
fn layout_events_defer_arrangement_during_drag_except_removal() {
    for modifier in [false, true] {
        let (mut reactor, wid, _, space, _, frame) = reactor_with_window_on_space1();
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        let source = crate::actor::drag::DragSource {
            window: wid,
            origin_frame: frame,
            last_frame: frame,
            origin_space: Some(space),
            current_space: Some(space),
            tiled: true,
        };
        if modifier {
            reactor.drag_manager.actor.begin_modifier(
                source,
                crate::actor::drag::MouseButton::Left,
                frame.mid(),
                crate::common::config::MouseAction::Move,
                crate::actor::drag::DragScene::default(),
            );
            reactor.drag_manager.actor.motion(crate::actor::drag::DragMotion {
                point: CGPoint::new(frame.mid().x + 30.0, frame.mid().y),
            });
        } else {
            reactor.drag_manager.actor.begin_native(source, Default::default());
        }
        assert!(reactor.is_in_drag());
        let added = WindowId::new(1, 2);
        reactor.insert_test_window_state(added, frame, None, true);
        let observe = || {
            LayoutEvent::TestWindowsObserved(
                space,
                vec![crate::layout_engine::WindowLayoutInfo {
                    window_id: added,
                    title: None,
                    ax_role: None,
                    ax_subrole: None,
                    is_resizable: true,
                    current_size: frame.size,
                    min_size: None,
                    max_size: None,
                }],
                None,
            )
        };
        let before = reactor.layout_calculations.len();
        reactor.handle_test_layout_event(observe());
        assert_eq!(reactor.layout_calculations.len(), before);
        assert!(reactor.test_active_workspace_windows(space).contains(&added));
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(added));
        assert_eq!(reactor.layout_calculations.len(), before + 1);
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        assert!(!reactor.is_in_drag());
        let before = reactor.layout_calculations.len();
        reactor.handle_test_layout_event(observe());
        assert_eq!(reactor.layout_calculations.len(), before + 1);
    }
}

#[test]
fn drag_time_removal_consumes_only_covered_deferred_work() {
    for (removed, force) in [(1, false), (2, false), (1, true)] {
        let (mut apps, mut reactor) = test_context();
        let spaces = [1, 2, 3].map(SpaceId::new);
        let frames =
            [0., 1000., 2000.].map(|x| CGRect::new(CGPoint::new(x, 0.), CGSize::new(1000., 800.)));
        reactor.handle_event(space_state_event(frames.to_vec(), spaces.map(Some).to_vec()));
        let windows = frames
            .into_iter()
            .enumerate()
            .map(|(i, frame)| {
                let mut window = make_window(i + 1);
                window.frame.origin = frame.origin;
                window
            })
            .collect();
        apps.make_app_and_settle(&mut reactor, 1, windows);
        let window = WindowId::new(1, 1);
        reactor.drag_manager.actor.begin_native(
            crate::actor::drag::DragSource {
                window,
                origin_frame: frames[0],
                last_frame: frames[0],
                origin_space: Some(spaces[0]),
                current_space: Some(spaces[0]),
                tiled: true,
            },
            Default::default(),
        );

        let before = reactor.layout_calculations.len();
        let mut window = make_window(4);
        window.frame.origin = frames[1].origin;
        reactor.handle_event(Event::WindowCreated(WindowId::new(1, 4), window, None, None));
        if force {
            let mut changes = Changes::default();
            changes.arrange(Some(spaces[1]), Presentation::Force);
            reactor.finish(changes, None, None);
        }
        assert_eq!(reactor.layout_calculations.len(), before);
        reactor.handle_event(Event::WindowDestroyed(WindowId::new(1, removed as u32 + 1)));
        assert!(reactor.is_in_drag());
        assert_eq!(&reactor.layout_calculations[before..], &[spaces[removed]]);

        reactor.handle_event(Event::DragCancel);
        let expected = if removed == 1 && !force {
            &spaces[..1]
        } else {
            &spaces[..2]
        };
        assert_eq!(&reactor.layout_calculations[before + 1..], expected);
        assert!(!reactor.is_in_drag());
    }
}

#[test]
fn scrolling_boundary_discards_the_original_focus_decision_after_switching() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let incoming = WindowId::new(1, 2);
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        window_id: Some(2),
        workspace: WorkspaceSelector::Index(1),
        follow: false,
    });
    apps.simulate_until_quiet(&mut reactor);
    reactor.config.settings.layout.scrolling.gestures.propagate_to_workspace_swipe = true;
    reactor.config.settings.gestures.skip_empty = false;
    reactor.config.settings.gestures.haptics_enabled = false;
    let (tx, mut raises) = actor::channel();
    reactor.communication_manager.raise_manager_tx = tx;

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_layout_response(
            changes,
            layout::EventResponse {
                boundary_hit: Some(Direction::Right),
                focus_window: Some(incoming),
                ..Default::default()
            },
            None,
        );
    });

    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
    let request = next_raise(&mut raises);
    assert_eq!(request.focus_window.map(|(window, _)| window), Some(incoming));
    assert_eq!(request.focus_quiet, Quiet::Yes);
    assert!(raises.try_recv().is_err());
}

#[test]
fn resizing_across_a_display_boundary_keeps_the_window_on_its_workspace() {
    let (mut reactor, window, _, source, _, initial, target_screen) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(source, window));
    let mut resized = initial;
    resized.size.width = 2.0 * (target_screen.mid().x - initial.origin.x);
    reactor.handle_event(Event::WindowFrameChanged(
        window,
        resized,
        None,
        Requested(false),
        Some(MouseState::Down),
    ));
    assert_eq!(
        reactor.drag_manager.actor.kind(),
        Some(crate::actor::drag::DragKind::NativeResize)
    );
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    assert_eq!(reactor.assigned_space_for_window_id(window), Some(source));
    assert!(reactor.state.windows.record(window).unwrap().pending_transfer().is_none());
}

#[test]
fn cross_display_drag_relocates_the_window_once_and_preserves_floating() {
    for (floating, last_frame_delayed) in [(false, false), (true, false), (false, true)] {
        let (mut reactor, wid, wsid, space1, space2, initial_frame, screen2) =
            reactor_with_window_on_space1_two_displays();
        let screen1 = reactor.space_state.screen_by_space(space1).unwrap().frame;
        let mut screen3 = screen2;
        screen3.origin.x += screen2.size.width;
        reactor.handle_event(space_state_event(vec![screen1, screen2, screen3], vec![
            Some(space1),
            Some(space2),
            Some(SpaceId::new(3)),
        ]));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
        let source = reactor.state.windows.workspace_for_window(wid).unwrap();
        if floating {
            reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space1, wid));
            reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
            reactor.layout_manager.layout_engine.store_floating_position(
                source,
                wid,
                initial_frame,
            );
        }
        // Use the accepted frame after tiling. Changing its size on mouse-down
        // would send a resize rather than a native move.
        let initial_frame = reactor.state.windows.window(wid).unwrap().frame_monotonic;
        let released = CGRect::new(
            CGPoint::new(screen2.origin.x + 120.0, initial_frame.origin.y),
            initial_frame.size,
        );
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            if last_frame_delayed {
                let mut intermediate = reactor.state.windows.window(wid).unwrap().frame_monotonic;
                intermediate.origin.x += 25.;
                intermediate
            } else {
                released
            },
            None,
            Requested(false),
            Some(MouseState::Down),
        ));
        assert!(reactor.is_in_drag());
        let snapshot = |reactor: &Reactor, space| {
            let mut snapshot = forwarded_space_state(reactor.space_state.screens.clone());
            snapshot.membership_complete = true;
            snapshot.active_window_spaces.insert(wsid, space);
            Event::SpaceStateChanged(snapshot)
        };
        reactor.handle_event(snapshot(&reactor, space2));
        assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
        if last_frame_delayed {
            window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
        }
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        window_server::set_window_spaces_override(wsid, None);
        assert!(!reactor.is_in_drag());
        assert_eq!(
            reactor.assigned_space_for_window_id(wid),
            Some(space2),
            "floating={floating}, last_frame_delayed={last_frame_delayed}"
        );

        reactor.handle_event(snapshot(&reactor, space1));
        assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
        reactor.handle_event(snapshot(&reactor, space2));
        let before = reactor.layout_calculations.len();
        reactor.handle_event(snapshot(&reactor, space2));
        assert_eq!(reactor.layout_calculations.len(), before);

        let engine = &reactor.layout_manager.layout_engine;
        let workspaces = engine.workspaces();
        let source_layout = workspaces.active_layout(space1, source).unwrap();
        let (target, target_layout) = workspaces.active_layout_for_space(space2).unwrap();
        assert!(!workspaces[source].layout_system.contains_window(source_layout, wid));
        assert_eq!(
            workspaces[target].layout_system.contains_window(target_layout, wid),
            !floating
        );
        assert_eq!(engine.is_window_floating(wid), floating);
        if floating {
            assert_eq!(engine.get_floating_position(source, wid), None);
            assert_eq!(engine.get_floating_position(target, wid), Some(released));
        }
    }
}

#[test]
fn new_window_under_a_held_pointer_waits_for_a_frame_change_before_dragging() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    apps.requests();
    let wid = WindowId::new(1, 2);
    let frame = CGRect::new(CGPoint::new(200., 200.), CGSize::new(500., 500.));
    window_server::set_cursor_location_override(Some(frame.mid()));
    reactor.handle_event(Event::WindowCreated(
        wid,
        make_window_info(frame, None, "Detached tab", None),
        None,
        Some(MouseState::Down),
    ));
    window_server::set_cursor_location_override(None);
    assert!(reactor.state.windows.is_admitted(wid));
    assert!(
        !reactor.is_in_drag(),
        "creation alone must not acquire drag ownership"
    );

    let original = reactor.state.windows.window(wid).unwrap().frame_monotonic;
    let frame_changed = |frame| {
        Event::WindowFrameChanged(wid, frame, None, Requested(false), Some(MouseState::Down))
    };
    reactor.handle_event(frame_changed(original));
    assert!(!reactor.is_in_drag());

    let mut moved = original;
    moved.origin.x += 25.;
    reactor.handle_event(frame_changed(moved));
    assert!(reactor.is_dragging_window(wid));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    assert!(!reactor.is_in_drag());
}

#[test]
fn unrelated_native_resize_cannot_steal_a_drag_or_revive_its_transfer() {
    let (mut reactor, wid, wsid, space1, space2, frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    let workspace = reactor.state.windows.workspace_for_window(wid).unwrap();
    let other = WindowId::new(wid.pid, 2);
    reactor.add_test_window(other, WindowServerId::new(102), Some(space1), frame);
    assert!(reactor.assign_test_window_to_workspace(space1, other, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, other));
    let transfer_frame = CGRect::new(screen2.origin, frame.size);
    reactor.state.windows.request_transfer(wid, Some(transfer_frame), space1, false);
    let drag_frame = CGRect::new(CGPoint::new(screen2.origin.x + 80., 60.), frame.size);
    let moved = |window, frame| {
        Event::WindowFrameChanged(window, frame, None, Requested(false), Some(MouseState::Down))
    };
    reactor.handle_event(moved(wid, drag_frame));
    let mut resized = reactor.state.windows.window(other).unwrap().frame_monotonic;
    resized.size.width += 80.;
    reactor.handle_event(moved(other, resized));

    assert!(reactor.state.windows.record(wid).unwrap().pending_transfer().is_none());
    let mut restated = forwarded_space_state(reactor.space_state.screens.clone());
    restated.membership_complete = true;
    restated.active_window_spaces.insert(wsid, space2);
    reactor.handle_event(Event::SpaceStateChanged(restated));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(other), Some(space1));
}

#[test]
fn floating_drag_never_latches_a_drop_and_stores_the_release_frame() {
    let (mut reactor, floating_wid, space1, _screen, floating_frame) =
        reactor_with_floating_window();
    let workspace = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .active_workspace(space1)
        .expect("workspace");

    // A tiled neighbour under the floating window. Overlapping it fully makes the
    // drag-swap scorer latch a swap candidate on the first drag frame.
    let tiled_wid = WindowId::new(1, 2);
    reactor.add_test_window(tiled_wid, WindowServerId::new(102), Some(space1), floating_frame);
    assert!(reactor.assign_test_window_to_workspace(space1, tiled_wid, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, tiled_wid));
    assert!(!reactor.layout_manager.layout_engine.is_window_floating(tiled_wid));

    let latched_frame = CGRect::new(
        CGPoint::new(floating_frame.origin.x + 10., floating_frame.origin.y + 10.),
        floating_frame.size,
    );
    reactor.handle_event(Event::WindowFrameChanged(
        floating_wid,
        latched_frame,
        None,
        Requested(false),
        Some(MouseState::Down),
    ));
    assert!(reactor.drag_manager.actor.is_active());
    assert!(reactor.drag_manager.actor.target().is_none());

    // Keep dragging with the swap still latched, then release.
    let released_frame = CGRect::new(
        CGPoint::new(floating_frame.origin.x + 40., floating_frame.origin.y + 60.),
        floating_frame.size,
    );
    reactor.handle_event(Event::WindowFrameChanged(
        floating_wid,
        released_frame,
        None,
        Requested(false),
        Some(MouseState::Down),
    ));
    assert!(reactor.drag_manager.actor.is_active());
    assert!(reactor.drag_manager.actor.target().is_none());
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    assert!(!reactor.drag_manager.actor.is_active());
    assert!(reactor.layout_manager.layout_engine.is_window_floating(floating_wid));
    let stored = reactor
        .layout_manager
        .layout_engine
        .get_floating_position(workspace, floating_wid)
        .expect("floating position");
    assert!(
        stored.same_as(released_frame),
        "mouse-up must store where the window was released, not where the swap latched: {stored:?}"
    );
}

#[test]
fn cancelling_tiled_modifier_move_reconciles_layout() {
    let (mut reactor, wid, _wsid, space, _space2, frame, _) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    let source = crate::actor::drag::DragSource {
        window: wid,
        origin_frame: frame,
        last_frame: frame,
        origin_space: Some(space),
        current_space: Some(space),
        tiled: true,
    };

    reactor.drag_manager.actor.begin_modifier(
        source,
        crate::actor::drag::MouseButton::Left,
        frame.mid(),
        crate::common::config::MouseAction::Move,
        crate::actor::drag::DragScene::default(),
    );
    reactor.drag_manager.actor.motion(crate::actor::drag::DragMotion {
        point: CGPoint::new(frame.mid().x + 30.0, frame.mid().y),
    });
    assert!(reactor.is_in_drag());
    let before = reactor.layout_calculations.len();
    reactor.handle_test_layout_command(LayoutCommand::Balance);
    assert_eq!(reactor.layout_calculations.len(), before);
    reactor.handle_event(Event::DragCancel);
    assert_eq!(reactor.layout_calculations.len() - before, 1);
    reactor.drag_manager.actor.begin_modifier(
        source,
        crate::actor::drag::MouseButton::Left,
        frame.mid(),
        crate::common::config::MouseAction::Move,
        crate::actor::drag::DragScene::default(),
    );
    reactor.drag_manager.actor.motion(crate::actor::drag::DragMotion {
        point: CGPoint::new(frame.mid().x + 30.0, frame.mid().y),
    });
    let mut config = reactor.config.clone();
    config.settings.drag_drop.enabled = false;
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::ConfigUpdated(config));
    assert!(!reactor.drag_manager.actor.is_active());
    assert_eq!(&reactor.layout_calculations[before..], &[space, SpaceId::new(2)]);
}

#[test]
fn frame_echo_reading_mouse_up_does_not_end_a_modifier_drag() {
    let (mut reactor, wid, _wsid, space, _space2, frame, _) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
    reactor.drag_manager.actor.begin_modifier(
        crate::actor::drag::DragSource {
            window: wid,
            origin_frame: frame,
            last_frame: frame,
            origin_space: Some(space),
            current_space: Some(space),
            tiled: true,
        },
        crate::actor::drag::MouseButton::Left,
        frame.mid(),
        crate::common::config::MouseAction::Move,
        crate::actor::drag::DragScene::default(),
    );
    let moved = CGRect::new(CGPoint::new(frame.origin.x + 30.0, frame.origin.y), frame.size);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));
    assert!(reactor.drag_manager.actor.is_active());

    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    assert!(!reactor.drag_manager.actor.is_active());
}

#[test]
fn stale_user_space_disappearance_does_not_restore_old_display_assignment() {
    let (mut reactor, wid, wsid, space1, space2, _) = reactor_with_window_moved_to_space2();

    window_server_destroyed(&mut reactor, wsid, space1, SpaceEventKind::User);

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert!(reactor.state.windows.is_window_visible(wsid));

    reactor.reconcile_windows_with_authoritative_spaces();

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "late disappearance from the old display must not drag a moved window back"
    );
}

#[test]
fn stale_user_space_appearance_does_not_restore_old_display_assignment() {
    let (mut reactor, wid, wsid, space1, space2, _) = reactor_with_window_moved_to_space2();

    window_server_appeared(&mut reactor, wsid, space1, SpaceEventKind::User);

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));

    assert!(reactor.state.windows.is_window_visible(wsid));

    reactor.reconcile_windows_with_authoritative_spaces();

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "late appearance on the old display must not overwrite the newer target assignment"
    );
}

#[test]
fn stale_user_space_appearance_is_ignored_when_server_state_already_matches_pending_target() {
    let (mut reactor, wid, wsid, space1, space2, _frame) = reactor_with_window_moved_to_space2();
    let space1_workspace = reactor.test_workspace(space1, 0);

    assert!(reactor.assign_test_window_to_workspace(space1, wid, space1_workspace));
    reactor.state.windows.set_window_server_space(wsid, Some(space1));
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    let target_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    reactor.transaction_manager.store_txid(wsid, txid, target_frame);

    window_server_appeared(&mut reactor, wsid, space2, SpaceEventKind::User);

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space1));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    assert_eq!(
        reactor.authoritative_space_for_window_id(wid),
        Some(space1),
        "late appearance from the old display should be ignored once Rift has already committed the new server-space target"
    );
}

#[test]
fn stale_user_space_appearance_is_ignored_when_authoritative_window_space_differs() {
    let (mut reactor, wid, wsid, space1, space2, _frame) = reactor_with_window_moved_to_space2();
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));

    window_server_appeared(&mut reactor, wsid, space1, SpaceEventKind::User);

    crate::sys::window_server::set_window_spaces_override(wsid, None);

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(reactor.authoritative_space_for_window_id(wid), Some(space2));
}

#[test]
fn hidden_window_can_move_to_another_native_space_without_staying_pinned_to_old_display() {
    let mut reactor = test_reactor_with_workspace_count(2);
    let pid = 1;
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let right = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new(121);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));

    reactor.add_test_app(pid);

    let workspaces = reactor.test_workspace_ids(space1);
    let hidden_workspace = workspaces[0];
    let visible_workspace = workspaces[1];
    let _ = reactor.test_workspace_ids(space2);

    reactor.add_test_window(wid, wsid, Some(space1), frame);

    assert!(reactor.set_test_active_workspace(space1, visible_workspace));
    assert!(reactor.assign_test_window_to_workspace(space1, wid, hidden_workspace));
    assert_eq!(reactor.hidden_assigned_space_for_window_id(wid), Some(space1));

    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
    window_server_appeared(&mut reactor, wsid, space2, SpaceEventKind::User);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    let mut snapshot = forwarded_space_state(reactor.space_state.screens.clone());
    snapshot.membership_complete = true;
    snapshot.active_window_spaces.insert(wsid, space2);
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    crate::sys::window_server::set_window_spaces_override(wsid, None);

    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(reactor.authoritative_space_for_window_id(wid), Some(space2));
}

#[test]
fn discovery_prefers_authoritative_space_over_geometry_when_displays_overlap_workspaces() {
    let (mut reactor, wid, wsid, space1, space2, _moved_frame) =
        reactor_with_window_moved_to_space2();
    let conflicting_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));

    reactor
        .state
        .windows
        .window_mut(wid)
        .expect("window should exist")
        .frame_monotonic = conflicting_frame;
    reactor.track_test_window_server_info(wsid, wid.pid, conflicting_frame);

    assert_eq!(
        reactor
            .discovery_spaces_for_window(wid, reactor.current_reported_space_for_window_id(wid))
            .1,
        Some(space2),
        "discovery should stay in the authoritative native space instead of hopping to another display's geometry"
    );
    assert_ne!(
        reactor
            .discovery_spaces_for_window(wid, reactor.current_reported_space_for_window_id(wid))
            .1,
        Some(space1),
        "same-index workspaces on other displays must stay isolated"
    );
}

#[test]
fn inventory_reuses_one_native_resolution_for_existing_and_replacement_ax_identity() {
    for replacement in [false, true] {
        let (mut reactor, wid, wsid, space, _, _) = reactor_with_window_on_space1();
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        let next = if replacement {
            WindowId::new(wid.pid, 99)
        } else {
            wid
        };
        let info = reactor.state.windows.window(wid).unwrap().info.clone();
        let before = crate::sys::window_server::window_space_query_count();
        reactor.commit_test(|reactor, changes| {
            reactor.on_windows_discovered_with_app_info(
                changes,
                wid.pid,
                vec![(next, info)],
                vec![next],
                None,
            )
        });
        assert_eq!(crate::sys::window_server::window_space_query_count() - before, 1);
        assert_eq!(reactor.state.windows.tracked_window_id(wsid), Some(next));
        assert_eq!(reactor.assigned_space_for_window_id(next), Some(space));
        reactor.state.windows.debug_assert_invariants();
    }
}

#[test]
fn recent_cross_display_move_ignores_conflicting_geometry_space_change() {
    let (mut reactor, wid, wsid, _space1, space2, _) = reactor_with_window_moved_to_space2();
    let conflicting_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        conflicting_frame,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
}

#[test]
fn central_space_resolution_prefers_recent_move_target_over_stale_server_space() {
    let (mut reactor, wid, wsid, space1, space2, moved_frame) =
        reactor_with_window_moved_to_space2();

    reactor.state.windows.set_window_server_space(wsid, Some(space1));

    assert_eq!(reactor.authoritative_space_for_window_id(wid), Some(space2));
    assert_eq!(
        reactor.best_space_for_window(&moved_frame, Some(wsid)),
        Some(space2),
        "core space resolution should prefer the recent move target when geometry and assignment agree"
    );
}

#[test]
fn active_space_membership_refresh_does_not_overwrite_recent_move_target() {
    let (mut reactor, wid, wsid, space1, space2, _) = reactor_with_window_moved_to_space2();

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![(wsid, Some(space1))],
            true,
            &[],
        )
    });

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert_eq!(
        reactor.state.windows.window_server_space(wsid),
        Some(space2),
        "active-space reconciliation must not overwrite a recent cross-display move with stale membership"
    );
    assert!(reactor.state.windows.is_window_visible(wsid));
}

#[test]
fn known_fullscreen_window_appearance_removes_window_from_layout() {
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let wid = WindowId::new(1, 1);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(1), Some(wid));

    assert!(has_window_in_layout(&mut reactor, user_space, frame, wid));
    let wsid = reactor.state.windows.window(wid).unwrap().info.sys_id.unwrap();

    let before = reactor.layout_calculations.len();
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert_eq!(reactor.layout_calculations.len() - before, 1);
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert_eq!(reactor.layout_calculations.len() - before, 1);
    assert!(reactor.state.windows.contains_window(wid));
    reactor.state.windows.debug_assert_invariants();

    assert!(
        !has_window_in_layout(&mut reactor, user_space, frame, wid),
        "managed window should be removed from layout when it enters native fullscreen"
    );
    assert!(
        reactor
            .state
            .windows
            .native_fullscreen_record_for_window_server_id(wsid)
            .is_some_and(|record| record.fullscreen_space == fullscreen_space),
        "fullscreen transition should record suspended window state"
    );
}

#[test]
fn known_window_server_appearance_restores_same_workspace_after_fullscreen() {
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let wid = WindowId::new(1, 1);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(1), Some(wid));

    let wsid = reactor.state.windows.window(wid).unwrap().info.sys_id.unwrap();
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert!(!has_window_in_layout(&mut reactor, user_space, frame, wid));

    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);

    assert!(
        has_window_in_layout(&mut reactor, user_space, frame, wid),
        "managed window should return to layout when native fullscreen exits back to the same space"
    );
}

#[test]
fn fullscreen_tracking_survives_until_ax_window_id_arrives() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let pid: pid_t = 61;
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 1);
    let frame = CGRect::new(CGPoint::new(50., 50.), CGSize::new(900., 700.));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(user_space)]));

    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.pending-fullscreen".to_string()),
            localized_name: Some("Pending Fullscreen".to_string()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    reactor.track_test_window_server_info(wsid, pid, frame);

    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);

    assert!(
        reactor
            .state
            .windows
            .pending_native_fullscreen_record_for_window_server_id(wsid)
            .is_some_and(|record| {
                record.pid == pid
                    && record.last_known_user_space == Some(user_space)
                    && record.fullscreen_space == fullscreen_space
            }),
        "fullscreen lifecycle should be retained by wsid until AX tracking binds the window"
    );
    assert!(
        matches!(app_rx.try_recv(), Ok((_, Request::RefreshWindowInventory(_)))),
        "fullscreen appearance without AX tracking should still request a visible-window refresh"
    );

    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);

    assert!(
        app_rx.try_recv().is_err(),
        "fullscreen exit should coalesce behind the in-flight inventory"
    );

    reactor.discover_test_windows(
        pid,
        vec![(
            wid,
            make_window_info(frame, Some(wsid), "Recovered Window", None),
        )],
        vec![wid],
    );
    assert!(
        matches!(app_rx.try_recv(), Ok((_, Request::RefreshWindowInventory(_)))),
        "completing the in-flight inventory should issue the queued refresh"
    );

    assert!(
        reactor
            .state
            .windows
            .pending_native_fullscreen_record_for_window_server_id(wsid)
            .is_none(),
        "binding the AX window id should consume the pending fullscreen record"
    );
    assert!(
        reactor.state.windows.native_fullscreen_record_for_window(wid).is_none(),
        "once the window is back on its user space, the fullscreen lifecycle should retire"
    );
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(user_space));
}

#[test]
fn fullscreen_does_not_suppress_other_same_pid_windows() {
    let (mut reactor, original_wid, original_wsid, user_space, _other_space, frame) =
        reactor_with_window_on_space1();
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let second_wid = WindowId::new(original_wid.pid, 1002);
    let second_wsid = WindowServerId::new(10002);

    window_server_appeared(
        &mut reactor,
        original_wsid,
        fullscreen_space,
        SpaceEventKind::Fullscreen,
    );

    reactor.handle_event(Event::WindowCreated(
        second_wid,
        make_window_info(frame, Some(second_wsid), "Second Window", None),
        Some(crate::sys::window_server::WindowServerInfo {
            id: second_wsid,
            pid: original_wid.pid,
            layer: 0,
            frame,
            min_frame: frame.size,
            max_frame: frame.size,
        }),
        None,
    ));

    assert_eq!(
        reactor.assigned_space_for_window_id(second_wid),
        Some(user_space)
    );
}

#[test]
fn fullscreen_exit_removes_non_queryable_duplicate_from_layout() {
    let (mut reactor, original_wid, original_wsid, user_space, other_space, frame) =
        reactor_with_window_on_space1();
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let duplicate_wid = WindowId::new(original_wid.pid, 27481);
    let duplicate_wsid = WindowServerId::new(27481);
    let active_workspace = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .active_workspace(user_space)
        .expect("active workspace");

    window_server_appeared(
        &mut reactor,
        original_wsid,
        fullscreen_space,
        SpaceEventKind::Fullscreen,
    );

    reactor.add_test_window_with_manageability(
        duplicate_wid,
        duplicate_wsid,
        Some(fullscreen_space),
        frame,
        false,
    );

    window_server_appeared(
        &mut reactor,
        duplicate_wsid,
        fullscreen_space,
        SpaceEventKind::Fullscreen,
    );

    assert!(reactor.assign_test_window_to_workspace(user_space, duplicate_wid, active_workspace));
    // Seed a stale persisted projection. WindowAdded itself must now reject
    // logically unavailable windows instead of manufacturing this ghost.
    let engine = &mut reactor.layout_manager.layout_engine;
    let layout = engine.workspaces().active_layout(user_space, active_workspace).unwrap();
    engine.workspaces_mut()[active_workspace]
        .layout_system
        .update(WindowChange::Add(layout, duplicate_wid, None));
    assert!(has_window_in_layout(
        &mut reactor,
        user_space,
        frame,
        duplicate_wid
    ));
    assert!(
        reactor.create_window_data(duplicate_wid).is_none(),
        "duplicate is absent from query windows because it is not manageable"
    );

    reactor.mark_test_window_visible_in_space(duplicate_wsid, user_space);
    window_server_appeared(&mut reactor, duplicate_wsid, user_space, SpaceEventKind::User);

    assert!(
        !has_window_in_layout(&mut reactor, user_space, frame, duplicate_wid),
        "fullscreen restore must evict non-queryable duplicate layout ghosts"
    );
    assert_eq!(
        reactor.state.windows.workspace_for_window(duplicate_wid),
        Some(active_workspace)
    );

    reactor.handle_event(space_state_event(vec![frame], vec![Some(other_space)]));
    assert_eq!(
        reactor.state.windows.workspace_for_window(duplicate_wid),
        Some(active_workspace)
    );
    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    assert_eq!(
        reactor.state.windows.workspace_for_window(duplicate_wid),
        Some(active_workspace)
    );
    assert!(
        !has_window_in_layout(&mut reactor, user_space, frame, duplicate_wid),
        "ghost must not reappear when switching back to the original space"
    );
}

#[test]
fn fullscreen_restore_uses_live_rekeyed_window_id() {
    let (mut reactor, old_wid, wsid, user_space, _other_space, frame) =
        reactor_with_window_on_space1();
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let new_wid = WindowId::new(old_wid.pid, 1999);

    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);

    reactor.state.windows.set_window_server_space(wsid, Some(fullscreen_space));
    rekey_window(&mut reactor, old_wid, new_wid);

    assert!(
        reactor.state.windows.window(old_wid).is_none(),
        "rekey should retire the old AX window id before fullscreen restore"
    );

    assert!(reactor.state.windows.native_fullscreen_record_for_window(new_wid).is_some());
    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);

    assert!(has_window_in_layout(&mut reactor, user_space, frame, new_wid));
    assert!(!has_window_in_layout(&mut reactor, user_space, frame, old_wid));
}

#[test]
fn known_window_server_appearance_restores_layout_membership_without_reassignment() {
    let (mut reactor, wid, wsid, user_space, _other_space, frame) = reactor_with_window_on_space1();

    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(user_space, wid));
    assert!(has_window_in_layout(&mut reactor, user_space, frame, wid));

    reactor.handle_test_layout_event(LayoutEvent::WindowRemovedPreserveFloating(wid));

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(user_space));
    assert!(
        !has_window_in_layout(&mut reactor, user_space, frame, wid),
        "temporary removal should clear active layout membership before the appearance event"
    );

    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);

    assert!(
        has_window_in_layout(&mut reactor, user_space, frame, wid),
        "same-space appearance should heal active layout membership even when workspace assignment already matches"
    );
}

#[test]
fn discovery_preserves_hidden_windows_on_their_original_same_display_space() {
    let mut reactor = test_reactor();
    let pid = 1;
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space1)]));
    reactor.add_test_app(pid);

    let space1_workspace = reactor.test_workspace(space1, 0);
    let space2_workspace = reactor.test_workspace(space2, 0);

    let windows = [
        (WindowId::new(pid, 1), WindowServerId::new(101), space1),
        (WindowId::new(pid, 2), WindowServerId::new(102), space1),
        (WindowId::new(pid, 3), WindowServerId::new(103), space2),
    ];

    for (wid, wsid, space) in windows {
        reactor.insert_test_window(wid, wsid, Some(space), frame, true);
    }

    assert!(reactor.assign_test_window_to_workspace(
        space1,
        WindowId::new(pid, 1),
        space1_workspace
    ));
    assert!(reactor.assign_test_window_to_workspace(
        space1,
        WindowId::new(pid, 2),
        space1_workspace
    ));
    assert!(reactor.assign_test_window_to_workspace(
        space2,
        WindowId::new(pid, 3),
        space2_workspace
    ));

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space2)]));
    reactor.state.windows.clear_visible_windows();
    reactor.state.windows.mark_window_visible(WindowServerId::new(103));
    reactor.commit_test(|reactor, changes| {
        reactor.on_windows_discovered_with_app_info(
            changes,
            pid,
            vec![],
            vec![WindowId::new(pid, 3)],
            None,
        )
    });

    let space1_workspaces = reactor.query_workspaces(Some(space1));
    let space2_workspaces = reactor.query_workspaces(Some(space2));
    let space1_count: usize = space1_workspaces.iter().map(|ws| ws.window_count).sum();
    let space2_count: usize = space2_workspaces.iter().map(|ws| ws.window_count).sum();

    assert_eq!(
        space1_count, 2,
        "inactive native space windows must stay on space1"
    );
    assert_eq!(
        space2_count, 1,
        "only the visible window should belong to space2"
    );
    assert!(reactor.test_workspace_for_window(space1, WindowId::new(pid, 1)).is_some());
    assert!(reactor.test_workspace_for_window(space1, WindowId::new(pid, 2)).is_some());
    assert!(reactor.test_workspace_for_window(space2, WindowId::new(pid, 1)).is_none());
    assert!(reactor.test_workspace_for_window(space2, WindowId::new(pid, 2)).is_none());
}

#[test]
fn forwarded_space_state_is_queued_during_mission_control_and_applied_on_exit() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let old_space = SpaceId::new(1);
    let new_space = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(old_space)]));
    reactor.handle_event(Event::MissionControlNativeEntered);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(new_space)]));

    assert_eq!(
        reactor
            .pending_space_change_manager
            .pending_space_change
            .as_ref()
            .map(|pending| pending.screens.iter().map(|screen| screen.space).collect::<Vec<_>>()),
        Some(vec![Some(new_space)])
    );

    reactor.handle_event(Event::MissionControlNativeExited);

    assert_eq!(reactor.workspace_command_space(), Some(new_space));
    assert!(reactor.pending_space_change_manager.pending_space_change.is_none());
}

#[test]
fn mission_control_exit_does_not_restore_cached_space_without_authoritative_snapshot() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let stale_space = SpaceId::new(1);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(stale_space)]));
    reactor.handle_event(Event::MissionControlNativeEntered);
    reactor.handle_event(space_state_event(vec![screen], vec![None]));
    reactor.handle_event(Event::MissionControlNativeExited);

    assert_eq!(reactor.workspace_command_space(), None);
    assert_eq!(reactor.space_state.screens[0].space, None);
}

#[test]
fn mission_control_exit_refresh_drops_windows_missing_from_origin_space_snapshot() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid: pid_t = 42;
    let moved = WindowId::new(pid, 1);
    let retained = WindowId::new(pid, 2);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, pid, make_windows(2));

    assert!(has_window_in_layout(&mut reactor, space, screen, moved));
    assert!(has_window_in_layout(&mut reactor, space, screen, retained));

    apps.windows.remove(&moved);
    let retained_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 2);
    reactor.space_state.membership_complete = true;
    reactor.commit_test(|reactor, changes| {
        reactor.refresh_windows_after_mission_control_with_active_windows(changes, vec![(
            retained_wsid,
            Some(space),
        )])
    });
    apps.simulate_until_quiet(&mut reactor);

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, moved),
        "window moved to another native space during Mission Control should be removed from the origin layout immediately"
    );
    assert!(has_window_in_layout(&mut reactor, space, screen, retained));
}

#[test]
fn mission_control_refresh_known_visible_fallback_does_not_restore_window_moved_to_other_space() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid: pid_t = 45;
    let moved = WindowId::new(pid, 1);
    let retained = WindowId::new(pid, 2);
    let retained_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 2);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, pid, make_windows(2));

    reactor.handle_test_workspace_command(space, &LayoutCommand::CreateWorkspace);

    // Absence alone is ordering evidence. Supply the actual native move that
    // distinguishes this case from a still-valid ordered-out window.
    let moved_wsid = reactor.test_window_server_id(moved);
    let other_space = SpaceId::new(2);
    window_server::set_window_spaces_override(moved_wsid, Some(vec![other_space.get()]));
    reactor.space_state.membership_complete = true;
    reactor.commit_test(|reactor, changes| {
        reactor.refresh_windows_after_mission_control_with_active_windows(changes, vec![(
            retained_wsid,
            Some(space),
        )])
    });
    apps.simulate_until_quiet(&mut reactor);

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, moved),
        "known_visible fallback must not recreate a layout ghost for a window missing from the authoritative active-space snapshot"
    );

    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, moved),
        "workspace switching must not re-project a window that Mission Control moved to another native space"
    );
    assert!(has_window_in_layout(&mut reactor, space, screen, retained));
    assert_eq!(reactor.assigned_space_for_window_id(moved), Some(other_space));
    window_server::set_window_spaces_override(moved_wsid, None);
}

#[test]
fn mission_control_enter_clears_active_drag_state() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let frame = CGRect::new(CGPoint::new(50., 50.), CGSize::new(100., 100.));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.insert_test_window_state(wid, frame, Some(WindowServerId::new(1)), true);
    reactor.ensure_active_drag(wid, &frame);

    assert!(reactor.drag_manager.actor.is_active());
    reactor.drag_manager.sync_motion_gate();
    assert!(
        reactor
            .drag_manager
            .native_motion_active
            .load(std::sync::atomic::Ordering::Acquire)
    );

    let (input_tx, _input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    reactor.handle_event(Event::MissionControlNativeEntered);

    assert!(!reactor.drag_manager.actor.is_active());
    assert!(
        !reactor
            .drag_manager
            .native_motion_active
            .load(std::sync::atomic::Ordering::Acquire)
    );

    reactor.handle_event(Event::MissionControlNativeExited);
}

#[test]
fn it_ignores_windows_on_disabled_spaces() {
    let (mut apps, mut reactor) = test_context();
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![None]));

    reactor.handle_events(apps.make_app(1, make_windows(1)));

    let state_before = apps.windows.clone();
    let _events = apps.simulate_events();
    assert_eq!(state_before, apps.windows, "Window should not have been moved",);

    // Make sure it doesn't choke on destroyed events for ignored windows.
    reactor.handle_event(Event::WindowDestroyed(WindowId::new(1, 1)));
    reactor.handle_event(Event::WindowCreated(
        WindowId::new(1, 2),
        make_window(2),
        None,
        Some(MouseState::Up),
    ));
    reactor.handle_event(Event::WindowDestroyed(WindowId::new(1, 2)));
}

#[test]
fn it_keeps_discovered_windows_on_their_initial_screen() {
    let (mut apps, mut reactor) = test_context();
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let screen2 = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(SpaceId::new(1)),
        Some(SpaceId::new(2)),
    ]));

    let mut windows = make_windows(2);
    windows[1].frame.origin = CGPoint::new(1100., 100.);
    reactor.handle_events(apps.make_app(1, windows));

    let _events = apps.simulate_events();
    assert_eq!(
        screen1,
        apps.windows.get(&WindowId::new(1, 1)).expect("Window was not resized").frame,
    );
    assert_eq!(
        screen2,
        apps.windows.get(&WindowId::new(1, 2)).expect("Window was not resized").frame,
    );
}

#[test]
fn it_ignores_windows_on_nonzero_layers() {
    let (mut apps, mut reactor) = test_context();
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(SpaceId::new(1))]));

    reactor.handle_events(apps.make_app_with_opts(1, make_windows(1), None, true, false));

    let state_before = apps.windows.clone();
    let _events = apps.simulate_events();
    assert_eq!(state_before, apps.windows, "Window should not have been moved",);

    // Make sure it doesn't choke on destroyed events for ignored windows.
    reactor.handle_event(Event::WindowDestroyed(WindowId::new(1, 1)));
    reactor.handle_event(Event::WindowCreated(
        WindowId::new(1, 2),
        make_window(2),
        None,
        Some(MouseState::Up),
    ));
    reactor.handle_event(Event::WindowDestroyed(WindowId::new(1, 2)));
}

#[test]
fn handle_layout_response_groups_windows_by_app_and_screen() {
    let (mut apps, mut reactor) = test_context();
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let screen2 = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(SpaceId::new(1)),
        Some(SpaceId::new(2)),
    ]));

    reactor.handle_events(apps.make_app(1, make_windows(2)));

    let mut windows = make_windows(2);
    windows[1].frame.origin = CGPoint::new(1100., 100.);
    reactor.handle_events(apps.make_app(2, windows));

    let _events = apps.simulate_events();
    while raise_manager_rx.try_recv().is_ok() {}

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_layout_response(
            changes,
            layout::EventResponse {
                changed: true,
                raise_windows: vec![
                    WindowId::new(1, 1),
                    WindowId::new(1, 2),
                    WindowId::new(2, 1),
                    WindowId::new(2, 2),
                ],
                focus_window: None,
                boundary_hit: None,
                ..crate::layout_engine::EventResponse::default()
            },
            None,
        )
    });
    let msg = raise_manager_rx.try_recv().expect("Should have sent an event").1;
    match msg {
        raise_manager::Event::RaiseRequest(RaiseRequest {
            raise_windows, focus_window, ..
        }) => {
            let raise_windows: HashSet<Vec<WindowId>> = raise_windows.into_iter().collect();
            let expected = [
                vec![WindowId::new(1, 1), WindowId::new(1, 2)],
                vec![WindowId::new(2, 1)],
                vec![WindowId::new(2, 2)],
            ]
            .into_iter()
            .collect();
            assert_eq!(raise_windows, expected);
            assert!(focus_window.is_none());
        }
        _ => panic!("Unexpected event: {msg:?}"),
    }
}

#[test]
fn handle_layout_response_includes_handles_for_raise_and_focus_windows() {
    let (mut apps, mut reactor) = test_context();
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;

    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    reactor.handle_events(apps.make_app(2, make_windows(1)));

    let _events = apps.simulate_events();
    while raise_manager_rx.try_recv().is_ok() {}
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_layout_response(
            changes,
            layout::EventResponse {
                changed: true,
                raise_windows: vec![WindowId::new(1, 1)],
                focus_window: Some(WindowId::new(2, 1)),
                boundary_hit: None,
                ..crate::layout_engine::EventResponse::default()
            },
            None,
        )
    });
    let msg = raise_manager_rx.try_recv().expect("Should have sent an event").1;
    match msg {
        raise_manager::Event::RaiseRequest(RaiseRequest { app_handles, .. }) => {
            assert!(app_handles.contains_key(&1));
            assert!(app_handles.contains_key(&2));
        }
        _ => panic!("Unexpected event: {msg:?}"),
    }
}

#[test]
fn workspace_switch_batches_all_window_positions_with_eui_enabled() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let _ = apps.requests();

    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: Some(2),
    });
    apps.simulate_until_quiet(&mut reactor);
    let _ = apps.requests();

    let before = reactor.layout_calculations.len();
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    assert_eq!(reactor.layout_calculations.len() - before, 1);

    let requests = apps.requests();
    assert!(
        requests.iter().any(|req| {
            matches!(
                req,
                Request::SetWindowFrames(positions, _, crate::actor::app::FrameMode::Position, true, _)
                    if positions.iter().any(|(wid, _)| *wid == WindowId::new(1, 1))
            )
        }),
        "expected a position-only workspace-switch batch with eui enabled: {requests:?}"
    );
}

#[test]
fn non_workspace_instant_layout_keeps_full_frame_batch() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let _ = apps.requests();

    let target = CGRect::new(CGPoint::new(25., 30.), CGSize::new(700., 650.));
    assert!({
        let bounds = super::animation::scrolling_bounds(&reactor, space);
        super::animation::AnimationManager::apply_layout(
            &mut reactor,
            space,
            &[(wid, target)],
            Presentation::Instant,
            None,
            bounds,
        )
    });

    let requests = apps.requests();
    assert!(
        requests.iter().any(|request| matches!(
            request,
            Request::SetWindowFrames(frames, _, crate::actor::app::FrameMode::Full, true, _)
                if frames.as_slice() == [(wid, target)]
        )),
        "ordinary instant layouts must retain full-frame writes: {requests:?}"
    );
    assert!(
        requests.iter().all(|request| !matches!(
            request,
            Request::SetWindowFrames(_, _, crate::actor::app::FrameMode::Position, _, _)
        )),
        "the workspace-switch-only request escaped into an ordinary instant layout: {requests:?}"
    );
}

#[test]
fn workspace_switch_layout_falls_back_to_full_frames_for_size_changes() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let _ = apps.requests();

    let target = CGRect::new(CGPoint::new(25., 30.), CGSize::new(700., 650.));
    assert!({
        let bounds = super::animation::scrolling_bounds(&reactor, space);
        super::animation::AnimationManager::apply_layout(
            &mut reactor,
            space,
            &[(wid, target)],
            Presentation::WorkspaceSwitch,
            None,
            bounds,
        )
    });

    let requests = apps.requests();
    assert!(
        requests.iter().any(|request| matches!(
            request,
            Request::SetWindowFrames(frames, _, crate::actor::app::FrameMode::Full, true, _)
                if frames.as_slice() == [(wid, target)]
        )),
        "workspace layouts with size changes must retain full-frame writes: {requests:?}"
    );
    assert!(
        requests.iter().all(|request| !matches!(
            request,
            Request::SetWindowFrames(_, _, crate::actor::app::FrameMode::Position, _, _)
        )),
        "a size-changing workspace layout must not use position-only writes: {requests:?}"
    );
}

#[test]
fn app_rescue_after_clamped_hide_is_hidden_again() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    let workspaces = reactor.test_workspace_ids(space);
    assert!(reactor.set_test_active_workspace(space, workspaces[1]));
    assert!(reactor.assign_test_window_to_workspace(space, wid, workspaces[0]));
    let _ = apps.requests();
    assert!(reactor.arrange_test(true, None));
    let hidden_target = reactor.transaction_manager.get_target_frame(wsid).unwrap();
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    let _ = apps.requests();
    let clamped = CGRect::new(
        CGPoint::new(hidden_target.origin.x, hidden_target.origin.y - 41.),
        hidden_target.size,
    );
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        clamped,
        Some(txid),
        Requested(true),
        Some(MouseState::Up),
    ));
    assert_eq!(
        reactor.layout_calculations.len(),
        before,
        "clamping must not cause a retry loop"
    );
    assert!(apps.requests().is_empty());

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        CGRect::new(CGPoint::new(10., 48.), hidden_target.size),
        Some(txid),
        Requested(false),
        Some(MouseState::Up),
    ));
    let requests = apps.requests();
    assert!(
        requests.iter().any(|req| matches!(req,
            Request::SetWindowFrames(frames, _, _, _, _)
                if frames.iter().any(|(id, frame)| *id == wid && frame.same_as(hidden_target))
        )),
        "an app moving its parked window back on screen must trigger another hide: {requests:?}"
    );
    assert_eq!(
        reactor.test_workspace_for_window(space, wid),
        Some(workspaces[0])
    );
}

#[test]
fn topology_change_clears_stale_pending_hide_target_before_next_workspace_layout() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let _ = apps.requests();

    let wsid = reactor.test_window_server_id(wid);
    let workspaces = reactor.test_workspace_ids(space);
    let hidden_workspace = workspaces[0];
    let active_workspace = workspaces[1];

    assert!(reactor.set_test_active_workspace(space, active_workspace));
    assert!(reactor.assign_test_window_to_workspace(space, wid, hidden_workspace));

    if let Some(window) = reactor.state.windows.window_mut(wid) {
        window.frame_monotonic = CGRect::new(CGPoint::new(200.0, 200.0), CGSize::new(400.0, 400.0));
    }

    let gaps = reactor.config.settings.layout.gaps.clone();
    let hidden_target = reactor
        .layout_manager
        .layout_engine
        .calculate_layout_with_virtual_workspaces(
            &reactor.state.windows,
            space,
            screen,
            &gaps,
            Default::default(),
            |query_wid| {
                reactor.state.windows.window(query_wid).map(|window| window.frame_monotonic)
            },
            &[screen],
        )
        .into_iter()
        .find(|(layout_wid, _)| *layout_wid == wid)
        .map(|(_, frame)| frame)
        .expect("inactive-workspace window should still be laid out to a hidden position");

    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, hidden_target);

    assert!(!reactor.arrange_test(true, None));
    assert!(
        apps.requests().is_empty(),
        "a stale pending target suppresses the hide write before topology invalidation"
    );

    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(space)],
        |state| {
            state.display_set_changed = true;
            state.active_window_spaces.insert(wsid, space);
        },
    ));
    let requests = apps.requests();
    assert!(
        requests.iter().any(|req| {
            matches!(req,
                Request::SetWindowFrames(frames, _, crate::actor::app::FrameMode::Full, true, _)
                    if frames.iter().any(|(req_wid, frame)| *req_wid == wid && frame.same_as(hidden_target))
            )
        }),
        "topology invalidation must resend the hidden-window frame write instead of treating the stale target as still pending: {requests:?}"
    );
}

#[test]
fn refreshing_hidden_window_does_not_steal_focus_across_displays() {
    for mouse_focus in [true, false] {
        let (mut apps, mut reactor) = test_context_with_workspace_count(2);
        let left_space = SpaceId::new(1);
        let right_space = SpaceId::new(2);
        let left = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        reactor.handle_event(space_state_event(vec![left, right], vec![
            Some(left_space),
            Some(right_space),
        ]));
        apps.make_app_and_settle(&mut reactor, 1, make_windows(2));
        let mut right_windows = make_windows(1);
        right_windows[0].frame.origin = CGPoint::new(1100., 100.);
        apps.make_app_and_settle(&mut reactor, 2, right_windows);

        let hidden = WindowId::new(1, 2);
        let destination = WindowId::new(2, 1);
        let inactive_workspace = reactor.test_workspace(left_space, 1);
        assert!(reactor.assign_test_window_to_workspace(left_space, hidden, inactive_workspace));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::WindowServerFocusChanged(WindowId::new(1, 1), left_space));
        reactor.config.settings.mouse_follows_focus = true;
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;

        if mouse_focus {
            reactor.handle_event(Event::MouseMoved(reactor.test_window_server_id(destination)));
        } else {
            reactor.handle_event(focus_display_command(DisplaySelector::Direction(
                Direction::Right,
            )));
        }
        let (_, event) =
            raise_rx.try_recv().expect("cross-display focus must request the destination");
        let request = match (event, mouse_focus) {
            (raise_manager::Event::MouseRaiseRequest(request, _), true)
            | (raise_manager::Event::RaiseRequest(request), false) => request,
            _ => panic!("expected focus request with the correct origin"),
        };
        assert_eq!(request.focus_window.map(|(wid, _)| wid), Some(destination));
        assert!(raise_rx.try_recv().is_err());
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(destination, right_space));

        // A complete native snapshot includes windows parked on inactive virtual
        // workspaces, and must not turn their membership refresh into a focus request.
        let mut snapshot = reactor.space_state.clone();
        snapshot.membership_complete = true;
        snapshot.active_window_spaces = [
            (reactor.test_window_server_id(WindowId::new(1, 1)), left_space),
            (reactor.test_window_server_id(hidden), left_space),
            (reactor.test_window_server_id(destination), right_space),
        ]
        .into_iter()
        .collect();
        reactor.handle_event(Event::SpaceStateChanged(snapshot));

        let requests: Vec<_> = std::iter::from_fn(|| raise_rx.try_recv().ok()).collect();
        assert!(
            requests.is_empty(),
            "refreshing an unfocused hidden window must not raise or warp back to its display: {requests:?}"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(destination)
        );

        // The same refresh must still repair focus when the hidden window itself
        // is native focus, rather than an unrelated inventory entry.
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::WindowServerFocusChanged(hidden, left_space));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(left_space, hidden));
        let (_, raise_manager::Event::RaiseRequest(request)) = raise_rx
            .try_recv()
            .expect("hidden native focus must select a visible replacement")
        else {
            panic!("expected focus request")
        };
        assert_eq!(
            request.focus_window.map(|(wid, _)| wid),
            Some(WindowId::new(1, 1))
        );
    }
}

#[test]
fn move_and_follow_focuses_the_survivor_on_the_native_destination() {
    let (mut apps, mut reactor, a, b) = two_displays(shared_settings());
    let moving = WindowId::new(1, 1);
    let visible = WindowId::new(2, 1);
    let mut destination_window = make_window(1);
    destination_window.frame.origin.x += shared_right().origin.x;
    apps.make_app_and_settle(&mut reactor, visible.pid, vec![destination_window]);
    let target_name = "Follow destination".to_owned();
    let target = reactor
        .layout_manager
        .layout_engine
        .workspaces_mut()
        .create_workspace(b, Some(target_name.clone()))
        .unwrap();
    let selector = WorkspaceSelector::Name(target_name);
    reactor.handle_test_workspace_command(b, &LayoutCommand::MoveWindowToWorkspace {
        workspace: selector.clone(),
        follow: false,
        window_id: Some(visible.idx.get()),
    });
    assert_eq!(reactor.state.windows.workspace_for_window(visible), Some(target));
    reactor.mark_test_window_visible_in_space(reactor.test_window_server_id(moving), a);
    reactor.mark_test_window_visible_in_space(reactor.test_window_server_id(visible), b);
    let (tx, mut raises) = actor::channel();
    reactor.communication_manager.raise_manager_tx = tx;

    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: selector,
        follow: true,
        window_id: Some(moving.idx.get()),
    });

    assert_eq!(reactor.state.windows.workspace_for_window(moving), Some(target));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(b),
        Some(target)
    );
    assert_eq!(
        reactor.best_space_for_window_id(moving),
        Some(a),
        "native move is still pending"
    );
    let request = next_raise(&mut raises);
    assert_eq!(request.focus_window.map(|(window, _)| window), Some(visible));
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(visible)
    );
    assert!(raises.try_recv().is_err());
}

#[test]
fn explicit_workspace_focus_supersedes_removal_refocus_through_native_ack() {
    let (_apps, mut reactor, a, b) = two_displays(Default::default());
    let departing = WindowId::new(1, 1);
    let selected = WindowId::new(1, 3);
    for (window, space, frame) in [
        (WindowId::new(1, 2), a, shared_left()),
        (selected, b, shared_right()),
    ] {
        reactor.add_test_window(
            window,
            WindowServerId::new(10000 + window.idx.get()),
            Some(space),
            frame,
        );
        reactor.assign_test_window_to_active_workspace(space, window);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, window));
    }
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(departing)
    );
    let (tx, mut raises) = actor::channel();
    reactor.communication_manager.raise_manager_tx = tx;

    reactor.commit_test(|reactor, changes| {
        reactor.dispatch(Event::WindowDestroyed(departing), changes).unwrap();
        reactor.dispatch_layout_command(
            changes,
            LayoutCommand::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(1),
                follow: true,
                window_id: Some(selected.idx.get()),
            },
            Some(b),
            false,
        );
    });

    let request = next_raise(&mut raises);
    assert_eq!(request.focus_window.map(|(window, _)| window), Some(selected));
    assert!(raises.try_recv().is_err());

    reactor.handle_event(Event::RaiseCompleted {
        window_id: selected,
        sequence_id: 42,
    });
    reactor.handle_event(Event::WindowServerFocusChanged(selected, b));

    assert!(matches!(
        raises.try_recv().unwrap().1,
        raise_manager::Event::RaiseCompleted { window_id, sequence_id: 42 }
            if window_id == selected
    ));
    assert!(
        raises.try_recv().is_err(),
        "native acknowledgement replayed the removal fallback"
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(selected)
    );
}

#[test]
fn pending_removal_refocus_during_auto_switch_uses_workspace_selection() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000.0, 1000.0))],
        vec![Some(space)],
    ));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(1));
    let window = WindowId::new(1, 1);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, window));
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.refocus_manager.refocus_state = RefocusState::Pending(space);
    reactor
        .workspace_switch_manager
        .start_workspace_switch(space, WorkspaceSwitchOrigin::Auto);

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_layout_response(changes, layout::EventResponse::default(), None)
    });

    let (_, request) = raise_rx.try_recv().expect("pending removal must refocus the survivor");
    let raise_manager::Event::RaiseRequest(request) = request else {
        panic!("expected focus request")
    };
    assert_eq!(request.focus_window.map(|(wid, _)| wid), Some(window));
    assert!(raise_rx.try_recv().is_err());

    // A queued fallback can finish after a subsequent workspace switch. Its
    // activation belongs to Rift and must not take the user back again.
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_event(Event::ApplicationGloballyActivated(window.pid));
    reactor.handle_event(Event::ApplicationMainWindowChanged(
        window.pid,
        Some(window),
        Quiet::Yes,
    ));
    reactor.handle_event(Event::ApplicationActivated(window.pid, request.focus_quiet));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
}

#[test]
fn empty_layout_response_during_auto_switch_does_not_refocus_cursor() {
    let mut reactor = test_reactor();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000.0, 1000.0))],
        vec![Some(space)],
    ));
    let (input_tx, mut input_rx) = actor::channel();
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.config.settings.mouse_follows_focus = true;
    reactor
        .workspace_switch_manager
        .start_workspace_switch(space, WorkspaceSwitchOrigin::Auto);

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_layout_response(changes, layout::EventResponse::default(), None)
    });

    assert!(
        input_rx.try_recv().is_err(),
        "an observational response must not warp the cursor"
    );
    assert!(
        raise_rx.try_recv().is_err(),
        "an observational response must not steal focus"
    );
}

#[test]
fn auto_workspace_switch_follows_activated_window_when_same_app_is_visible_elsewhere() {
    let (mut apps, mut reactor) = test_context();
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;

    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let stale_focus = WindowId::new(1, 1);
    let activated = WindowId::new(2, 1);
    let same_app_visible = WindowId::new(2, 2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_events(apps.make_app(1, make_windows(1)));
    apps.make_app_and_settle(&mut reactor, 2, make_windows(2));

    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, stale_focus));
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: None,
    });
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, activated));
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: None,
    });
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, stale_focus));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
    apps.simulate_until_quiet(&mut reactor);
    while raise_manager_rx.try_recv().is_ok() {}

    assert!(
        reactor.layout_manager.layout_engine.workspaces().is_window_in_active_workspace(
            &reactor.state.windows,
            space,
            same_app_visible
        ),
        "another window from the activated app should remain visible on the current workspace"
    );
    // Native ordering is independent of AX minimization and workspace ownership.
    let wsid = reactor.test_window_server_id(activated);
    let assignment = reactor.state.windows.workspace_for_window(activated);
    for event in [
        Event::WindowServerUnhidden(wsid),
        Event::WindowServerHidden(wsid),
        Event::WindowServerHidden(wsid),
        Event::WindowServerUnhidden(wsid),
        Event::WindowServerHidden(wsid),
    ] {
        reactor.handle_event(event);
        assert!(!reactor.state.windows.is_temporarily_unavailable(activated));
        assert_eq!(reactor.state.windows.workspace_for_window(activated), assignment);
    }
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_native_departure(
            changes,
            wsid,
            space,
            SpaceEventKind::User,
            topology_workflow::WindowServerDestroyedObservations {
                resolved_space: Some(space),

                ordered_in: Some(false),
                suitable: Some(true),
            },
        )
    });
    assert!(!reactor.state.windows.is_temporarily_unavailable(activated));
    let retired = reactor.state.windows.inventory_retirements(
        activated.pid,
        [same_app_visible],
        |_| false,
        |_, info| crate::model::window_store::InventoryWindowObservation {
            info,
            suitable: Some(true),
            ordered_in: Some(false),
        },
    );
    assert!(retired.is_empty());
    assert!(!reactor.state.windows.is_temporarily_unavailable(activated));
    // Drain the coalesced inventory request before testing activation itself.
    apps.requests();
    reactor.handle_event(Event::ApplicationGloballyActivated(activated.pid));
    reactor.handle_event(Event::WindowServerFocusChanged(same_app_visible, space));
    reactor.handle_event(Event::ApplicationMainWindowChanged(
        activated.pid,
        Some(activated),
        Quiet::No,
    ));
    assert_eq!(reactor.main_window(), Some(same_app_visible));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(0),
        "Carbon activation must wait for the app thread to resolve its AX focus"
    );
    let activation_requests = apps.requests();
    assert!(
        activation_requests
            .iter()
            .all(|request| !matches!(request, Request::RefreshWindowInventory(_))),
        "Carbon activation should not enumerate every AX window: {activation_requests:?}"
    );
    assert!(
        activation_requests.iter().any(
            |request| matches!(request, Request::ApplicationGloballyActivated(pid) if *pid == activated.pid)
        ),
        "Carbon activation should be reconciled on the app thread: {activation_requests:?}"
    );
    assert!(raise_manager_rx.try_recv().is_err());

    // This is the resolved event emitted by the app thread after it refreshes
    // the current main window and applies quiet-activation bookkeeping.
    reactor.handle_event(Event::ApplicationActivated(activated.pid, Quiet::No));

    let requests = apps.requests();
    assert!(
        requests.iter().any(|request| match request {
            Request::SetWindowFrames(frames, _, _, _, _) =>
                frames.iter().any(|(wid, _)| *wid == activated),
            _ => false,
        }),
        "auto workspace switch should arrange the activated window immediately: {requests:?}"
    );

    let msg = raise_manager_rx.try_recv().expect("Should have sent an event").1;
    match msg {
        raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, focus_quiet, .. }) => {
            assert_eq!(focus_window.map(|(wid, _)| wid), Some(activated));
            assert_eq!(focus_quiet, Quiet::Yes);
        }
        _ => panic!("Unexpected event: {msg:?}"),
    }
}

#[test]
fn same_app_native_focus_follows_window_to_workspace() {
    for mode in [LayoutMode::Traditional, LayoutMode::Scrolling] {
        for ax_first in [false, true] {
            let (mut apps, mut reactor) = test_context_with_workspace_count(2);
            let space = SpaceId::new(1);
            let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
            let first = WindowId::new(2, 1);
            let second = WindowId::new(2, 2);
            apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 2, make_windows(2));
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(1),
                follow: true,
                window_id: Some(second.idx.get()),
            });
            apps.simulate_until_quiet(&mut reactor);
            reactor.handle_event(Event::ApplicationMainWindowChanged(2, Some(second), Quiet::No));
            reactor.handle_event(Event::ApplicationGloballyActivated(second.pid));
            reactor.handle_event(Event::WindowServerFocusChanged(second, space));
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
                Some(1)
            );

            // Cmd+` changes native focus and AX main window without activating
            // the already-frontmost application again. Either event can arrive first.
            for window in [first, second] {
                let ax_event = Event::ApplicationMainWindowChanged(2, Some(window), Quiet::No);
                if ax_first {
                    reactor.handle_event(ax_event);
                    reactor.handle_event(Event::WindowServerFocusChanged(window, space));
                } else {
                    reactor.handle_event(Event::WindowServerFocusChanged(window, space));
                    reactor.handle_event(ax_event);
                }
                apps.simulate_until_quiet(&mut reactor);
                assert_eq!(
                    reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
                    Some(if window == first { 0 } else { 1 }),
                    "native focus must reveal {window:?} ({mode:?}, ax_first={ax_first})"
                );
                assert_eq!(
                    reactor.layout_manager.layout_engine.focused_window(),
                    Some(window)
                );
                assert!(screen.contains_rect(apps.windows[&window].frame));

                let updates = reactor.layout_calculations.len();
                reactor.handle_event(Event::WindowServerFocusChanged(window, space));
                assert_eq!(
                    reactor.layout_calculations.len(),
                    updates,
                    "duplicate focus must not arrange"
                );
                assert!(apps.requests().is_empty());
            }
        }
    }
}

#[test]
fn same_app_native_focus_respects_auto_switch_guards() {
    for guard in [
        "blacklist",
        "wake",
        "manual",
        "auto",
        "pending",
        "unmanaged",
        "disabled",
        "duplicate",
    ] {
        let (mut apps, mut reactor) = test_context_with_workspace_count(2);
        let space = SpaceId::new(1);
        let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        let visible = WindowId::new(2, 1);
        let hidden = if guard == "duplicate" {
            visible
        } else {
            WindowId::new(2, 2)
        };
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 2, make_windows(2));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(visible, space));
        apps.simulate_until_quiet(&mut reactor);
        let workspace = reactor.test_workspace(space, 1);
        assert!(reactor.assign_test_window_to_workspace(space, hidden, workspace));
        match guard {
            "blacklist" => reactor.config.settings.auto_focus_blacklist.push("com.testapp2".into()),
            "wake" => reactor.handle_event(Event::SystemWoke),
            "manual" | "auto" => {
                reactor.workspace_switch_manager.start_workspace_switch(
                    space,
                    if guard == "manual" {
                        WorkspaceSwitchOrigin::Manual
                    } else {
                        WorkspaceSwitchOrigin::Auto
                    },
                );
                if guard == "manual" {
                    // The manual guard also covers the interval after the
                    // native switch completes but before its focus settles.
                    reactor.workspace_switch_manager.active_workspace_switch = None;
                }
            }
            "pending" => {
                let wsid = WindowServerId::new(20_003);
                reactor.handle_event(Event::WindowServerAppeared(
                    wsid,
                    space,
                    SpaceEventKind::User,
                ));
                reactor.commit_test(|reactor, changes| {
                    reactor.update_partial_window_server_info(changes, vec![WindowServerInfo {
                        id: wsid,
                        pid: 2,
                        layer: 0,
                        frame: screen,
                        min_frame: CGSize::ZERO,
                        max_frame: CGSize::ZERO,
                    }])
                });
                assert!(reactor.state.windows.has_pending_window_for_pid(2));
            }
            "unmanaged" => {
                let window = reactor.state.windows.window_mut(hidden).unwrap();
                window.is_manageable = false;
                window.manage_override = Some(false);
            }
            "disabled" => reactor.active_spaces.clear(),
            "duplicate" => {}
            _ => unreachable!(),
        }
        apps.requests();
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;

        reactor.handle_event(Event::WindowServerFocusChanged(hidden, space));

        assert_eq!(
            reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
            Some(0),
            "native focus must respect {guard}"
        );
        assert!(
            raise_rx.try_recv().is_err(),
            "{guard} must not raise a hidden window"
        );
        assert!(
            apps.requests().is_empty(),
            "{guard} must not arrange hidden windows"
        );
    }
}

#[test]
fn native_focus_race_waits_for_new_window_activation() {
    let (mut apps, mut reactor) = test_context();
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    let space = SpaceId::new(1);
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let pid = 2;
    let old = WindowId::new(pid, 1);
    let new = WindowId::new(pid, 2);
    let new_wsid = WindowServerId::new(20_002);
    let new_info = WindowServerInfo {
        id: new_wsid,
        pid,
        layer: 0,
        frame,
        min_frame: CGSize::ZERO,
        max_frame: CGSize::ZERO,
    };

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, pid, make_windows(1));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);
    while raise_rx.try_recv().is_ok() {}

    reactor.handle_event(Event::WindowServerAppeared(
        new_wsid,
        space,
        SpaceEventKind::User,
    ));
    reactor.commit_test(|reactor, changes| {
        reactor.update_partial_window_server_info(changes, vec![new_info])
    });
    assert!(reactor.state.windows.has_pending_window_for_pid(pid));
    // A native membership snapshot confirms presence, not AX registration.
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![
                (reactor.test_window_server_id(old), Some(space)),
                (new_wsid, Some(space)),
            ],
            true,
            &[],
        )
    });
    assert!(reactor.state.windows.has_pending_window_for_pid(pid));
    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    reactor.handle_event(Event::WindowServerFocusChanged(old, space));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
    assert_ne!(reactor.layout_manager.layout_engine.focused_window(), Some(old));
    assert!(raise_rx.try_recv().is_err());

    // AX has not registered the native window yet, so its old main window is ambiguous.
    reactor.handle_event(Event::ApplicationActivated(pid, Quiet::No));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
    assert_ne!(reactor.layout_manager.layout_engine.focused_window(), Some(old));
    assert!(raise_rx.try_recv().is_err());

    reactor.handle_event(Event::WindowCreated(
        new,
        make_window_info(frame, Some(new_wsid), "New window", None),
        Some(new_info),
        None,
    ));
    assert!(!reactor.state.windows.has_pending_window_for_pid(pid));
    reactor.handle_event(Event::ApplicationMainWindowChanged(pid, Some(new), Quiet::No));
    reactor.handle_event(Event::ApplicationActivated(pid, Quiet::No));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
    assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(new));
    assert!(raise_rx.try_recv().is_err());
}

fn pending_activation_context() -> (Apps, Reactor, SpaceId, WindowId, WindowServerInfo) {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let frame = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let main = WindowId::new(2, 1);
    reactor.handle_event(space_state_event(vec![frame], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, main.pid, make_windows(1));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_event(Event::ApplicationGloballyActivated(main.pid));
    reactor.handle_event(Event::WindowServerFocusChanged(main, space));
    let info = WindowServerInfo {
        id: WindowServerId::new(20_002),
        pid: main.pid,
        layer: 0,
        frame,
        min_frame: CGSize::ZERO,
        max_frame: CGSize::ZERO,
    };
    (apps, reactor, space, main, info)
}

fn assert_repeated_activation_follows_main(
    apps: &mut Apps,
    reactor: &mut Reactor,
    space: SpaceId,
    main: WindowId,
) {
    for _ in 0..2 {
        reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
        apps.simulate_until_quiet(reactor);
        reactor.handle_event(Event::ApplicationMainWindowChanged(
            main.pid,
            Some(main),
            Quiet::No,
        ));
        reactor.handle_event(Event::ApplicationActivated(main.pid, Quiet::No));
        assert_eq!(
            reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
            Some(0)
        );
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));
        apps.simulate_until_quiet(reactor);
    }
}

#[test]
fn late_activation_cannot_switch_after_another_app_became_frontmost() {
    let (_, mut reactor, space, main, _) = pending_activation_context();
    reactor.handle_event(Event::ApplicationGloballyActivated(99));
    reactor.handle_event(Event::ApplicationActivated(main.pid, Quiet::No));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(1)
    );
}

#[test]
fn activation_follows_sole_admitted_window_without_ax_main_window() {
    let (mut apps, mut reactor, space, main, _) = pending_activation_context();
    reactor.handle_event(Event::ApplicationMainWindowChanged(main.pid, None, Quiet::No));
    assert_eq!(
        reactor
            .state
            .windows
            .window_ids_for_pid(main.pid)
            .filter(|wid| reactor.state.windows.is_admitted(*wid))
            .count(),
        1
    );
    assert!(!reactor.state.windows.has_pending_window_for_pid(main.pid));

    reactor.handle_event(Event::ApplicationActivated(main.pid, Quiet::No));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(0),
        "a sole admitted window must drive activation when AXMainWindow is missing"
    );
    assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));
    apps.simulate_until_quiet(&mut reactor);
}

#[test]
fn activation_follows_ax_restored_window_on_inactive_workspace() {
    for stale_metadata in [false, true] {
        let (mut apps, mut reactor, space, main, _) = pending_activation_context();
        let info = reactor.state.windows.window(main).unwrap().info.clone();
        let owner = reactor.state.windows.workspace_for_window(main);
        // ApplicationHidden/ApplicationShown use these same AX lifecycle events.
        reactor.handle_event(Event::WindowMinimized(main));
        if stale_metadata {
            reactor.state.windows.window_mut(main).unwrap().info.is_standard = false;
        }
        reactor.handle_event(Event::WindowDeminiaturized(main));
        if stale_metadata {
            reactor.handle_event(Event::WindowServerHidden(reactor.test_window_server_id(main)));
            reactor.discover_test_windows(main.pid, vec![(main, info)], vec![main]);
        }
        assert_eq!(reactor.state.windows.workspace_for_window(main), owner);
        reactor.handle_event(Event::ApplicationActivated(main.pid, Quiet::Yes));
        assert_eq!(
            reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
            Some(1),
            "restoration and quiet activation must not select the window's workspace"
        );
        assert_repeated_activation_follows_main(&mut apps, &mut reactor, space, main);
    }
}

#[test]
fn unmapped_native_disappearance_restores_repeated_activation() {
    for disappearance in 0..3 {
        let (mut apps, mut reactor, space, main, info) = pending_activation_context();
        reactor.handle_event(Event::WindowServerAppeared(info.id, space, SpaceEventKind::User));
        reactor.commit_test(|reactor, changes| {
            reactor.update_partial_window_server_info(changes, vec![info])
        });
        assert!(reactor.state.windows.has_pending_window_for_pid(main.pid));

        reactor.handle_event(match disappearance {
            0 => Event::WindowServerDestroyed(info.id, space, SpaceEventKind::User),
            1 => Event::WindowServerHidden(info.id),
            _ => Event::WindowClosed(info.id),
        });
        assert!(!reactor.state.windows.is_window_server_observed(info.id));
        assert!(!reactor.state.windows.has_pending_window_for_pid(main.pid));
        assert_repeated_activation_follows_main(&mut apps, &mut reactor, space, main);
    }
}

#[test]
fn ignored_native_window_does_not_block_repeated_activation() {
    for non_normal_layer in [true, false] {
        let (mut apps, mut reactor, space, main, mut info) = pending_activation_context();
        if non_normal_layer {
            info.layer = 1;
        } else {
            info.frame.size = CGSize::new(1., 1.);
        }
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_native_appearance(
                changes,
                info.id,
                space,
                SpaceEventKind::User,
                topology_workflow::WindowServerAppearedObservations {
                    resolved_space: Some(space),

                    last_known_user_space: Some(space),
                    window_server_info: Some(info),
                },
            )
        });
        // Later metadata snapshots must not turn an ignored window into a barrier.
        reactor.commit_test(|reactor, changes| {
            reactor.update_partial_window_server_info(changes, vec![info])
        });
        assert!(!reactor.state.windows.is_window_server_observed(info.id));
        assert!(!reactor.state.windows.has_pending_window_for_pid(main.pid));
        assert_repeated_activation_follows_main(&mut apps, &mut reactor, space, main);
    }
}

#[test]
fn wake_restored_activation_does_not_switch_workspace_before_user_input() {
    for woke in [true, false] {
        for input in [
            Event::MouseUp(crate::actor::drag::MouseButton::Left),
            Event::KeyboardInput,
        ] {
            let (mut apps, mut reactor) = test_context();
            let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
            let space = SpaceId::new(1);
            let activated = WindowId::new(2, 1);

            reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
            apps.make_app_and_settle(&mut reactor, 2, make_windows(2));
            reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, activated));
            reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(1),
                follow: false,
                window_id: None,
            });
            reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
            apps.simulate_until_quiet(&mut reactor);

            reactor.handle_event(if woke {
                Event::SystemWoke
            } else {
                Event::SessionDidBecomeActive
            });
            reactor.handle_event(Event::ApplicationGloballyActivated(activated.pid));
            reactor.handle_event(Event::ApplicationActivated(activated.pid, Quiet::No));

            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
                Some(0),
                "loginwindow's restored activation must not change virtual workspaces"
            );

            // A real input event ends lifecycle suppression, so normal click/Dock/keyboard
            // activation semantics continue to work after recovery.
            reactor.handle_event(input);
            reactor.handle_event(Event::ApplicationActivated(activated.pid, Quiet::No));
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
                Some(1),
                "auto workspace switching should resume after explicit user input"
            );
        }
    }
}

#[test]
fn dock_activation_does_not_reposition_visible_scrolling_window() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(600., 600.));
    let space = SpaceId::new(1);
    let pid = 2;
    let activated = WindowId::new(pid, 3);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, pid, make_windows(3));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, WindowId::new(pid, 1)));
    apps.simulate_until_quiet(&mut reactor);
    let _ = apps.requests();

    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    let _ = apps.requests();
    reactor.handle_event(Event::ApplicationMainWindowChanged(
        pid,
        Some(activated),
        Quiet::No,
    ));

    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::ApplicationActivated(pid, Quiet::No));
    assert_eq!(reactor.layout_calculations.len(), before);
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(activated)
    );
    assert!(
        apps.requests().is_empty(),
        "activating a visible scrolling window should not reposition the strip"
    );
}

#[test]
fn carbon_activation_is_replayed_when_it_arrives_before_app_registration() {
    let (mut apps, mut reactor) = test_context();
    let pid = 7;

    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    assert!(apps.requests().is_empty());

    reactor.handle_events(apps.make_app_with_opts(
        pid,
        make_windows(1),
        Some(WindowId::new(pid, 1)),
        true,
        true,
    ));

    let requests = apps.requests();
    assert!(
        requests.iter().any(
            |request| matches!(request, Request::ApplicationGloballyActivated(request_pid) if *request_pid == pid)
        ),
        "launching the current Carbon-frontmost app must replay activation on its app thread: {requests:?}"
    );
}

#[test]
fn duplicate_carbon_activation_is_forwarded_to_app_thread_once() {
    let (mut apps, mut reactor) = test_context();
    let pid = 7;

    reactor.handle_events(apps.make_app(pid, make_windows(1)));
    let _ = apps.requests();

    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    reactor.handle_event(Event::ApplicationGloballyActivated(pid));

    let activation_count = apps
        .requests()
        .iter()
        .filter(|request| matches!(request, Request::ApplicationGloballyActivated(request_pid) if *request_pid == pid))
        .count();
    assert_eq!(activation_count, 1);
}

#[test]
fn native_focus_refreshes_stale_window_admission() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(7, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, wid.pid, make_windows(1));
    let fresh = reactor.state.windows.window(wid).unwrap().info.clone();
    reactor.handle_event(Event::WindowMinimized(wid));
    let stale = reactor.state.windows.window_mut(wid).unwrap();
    stale.info.is_minimized = false;
    stale.is_manageable = false;
    let _ = apps.requests();
    assert!(reactor.query_window_info(wid).is_none());

    reactor.handle_event(Event::WindowServerFocusChanged(wid, space));
    let token = apps
        .requests()
        .into_iter()
        .find_map(|request| match request {
            Request::RefreshWindowInventory(token) => Some(token),
            _ => None,
        })
        .expect("native focus must refresh a known window with stale admission metadata");
    reactor.handle_event(Event::WindowsDiscovered {
        pid: wid.pid,
        token,
        successful: true,
        new: vec![(wid, fresh)],
        known_visible: vec![wid],
    });

    assert!(reactor.query_window_info(wid).is_some());
    assert!(has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn carbon_activation_refreshes_inventory_once_when_no_windows_are_admitted() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    apps.make_app_and_settle_on_screen(&mut reactor, screen, SpaceId::new(1), 7, make_windows(1));
    reactor.state.windows.window_mut(WindowId::new(7, 1)).unwrap().is_manageable = false;
    let _ = apps.requests();
    reactor.handle_event(Event::ApplicationGloballyActivated(7));
    reactor.handle_event(Event::ApplicationGloballyActivated(7));
    assert_eq!(
        apps.requests()
            .into_iter()
            .filter(|request| matches!(request, Request::RefreshWindowInventory(_)))
            .count(),
        1,
        "activation must recover missed window creation/show notifications"
    );
}

#[test]
fn focus_and_activation_do_not_rescan_intentionally_excluded_windows() {
    for case in [
        "healthy",
        "unmanaged",
        "minimized",
        "nonstandard",
        "child",
        "role",
        "layer",
    ] {
        for native_focus in [false, true] {
            let (mut apps, mut reactor) = test_context();
            let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
            let space = SpaceId::new(1);
            let wid = WindowId::new(7, 1);
            apps.make_app_and_settle_on_screen(
                &mut reactor,
                screen,
                space,
                wid.pid,
                make_windows(1),
            );
            let window = reactor.state.windows.window_mut(wid).unwrap();
            if case != "healthy" {
                window.is_manageable = false;
            }
            match case {
                "unmanaged" => window.manage_override = Some(false),
                "minimized" => window.info.is_minimized = true,
                "nonstandard" => window.info.is_standard = false,
                "child" => window.info.is_root = false,
                "role" => window.info.ax_role = Some("AXTextField".into()),
                "layer" => {
                    let wsid = WindowServerId(u32::MAX - 7);
                    window.info.sys_id = Some(wsid);
                    reactor.track_test_window_server_info(wsid, wid.pid, screen);
                    let mut info = reactor.state.windows.get_window_server_info(wsid).unwrap();
                    info.layer = 1;
                    reactor.state.windows.track_window_server_info(info);
                }
                _ => {}
            }
            let _ = apps.requests();
            reactor.handle_event(if native_focus {
                Event::WindowServerFocusChanged(wid, space)
            } else {
                Event::ApplicationGloballyActivated(wid.pid)
            });
            assert!(
                !apps
                    .requests()
                    .iter()
                    .any(|request| matches!(request, Request::RefreshWindowInventory(_))),
                "must not rescan {case} windows on native_focus={native_focus}"
            );
        }
    }
}

#[test]
fn carbon_activation_refreshes_inventory_when_windows_are_missing() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    apps.make_app_and_settle_on_screen(&mut reactor, screen, SpaceId::new(1), 7, make_windows(1));
    reactor.handle_event(Event::WindowDestroyed(WindowId::new(7, 1)));
    let _ = apps.requests();
    reactor.handle_event(Event::ApplicationGloballyActivated(7));
    assert!(
        apps.requests()
            .iter()
            .any(|request| matches!(request, Request::RefreshWindowInventory(_)))
    );
}

#[test]
fn carbon_activation_is_forwarded_during_refresh_quarantine() {
    let (mut apps, mut reactor) = test_context();
    let pid = 7;

    reactor.handle_events(apps.make_app(pid, make_windows(1)));
    let _ = apps.requests();
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));

    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    assert!(apps.requests().iter().any(
        |request| matches!(request, Request::ApplicationGloballyActivated(request_pid) if *request_pid == pid)
    ));
}

#[test]
fn mouse_hit_missing_from_inventory_refreshes_its_owner_once() {
    let mut reactor = test_reactor();
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.))],
        vec![Some(SpaceId::new(1))],
    ));
    let pid = 91;
    let wsid = WindowServerId::new(910);
    let (app_tx, mut app_rx) = actor::channel();
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.mouse-discovery".into()),
            localized_name: Some("Mouse Discovery".into()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });
    reactor.state.windows.track_window_server_info(WindowServerInfo {
        id: wsid,
        pid,
        layer: 0,
        frame: CGRect::new(CGPoint::ZERO, CGSize::new(800.0, 600.0)),
        min_frame: CGSize::ZERO,
        max_frame: CGSize::ZERO,
    });
    reactor.handle_event(Event::MouseMoved(wsid));
    let (_, Request::RefreshWindowInventory(token)) = app_rx.try_recv().unwrap() else {
        panic!("expected inventory refresh");
    };
    reactor.handle_event(Event::MouseMoved(wsid));
    assert!(app_rx.try_recv().is_err());
    assert!(!reactor.window_inventory_manager.pending.contains(&pid));
    reactor.handle_event(Event::WindowsDiscovered {
        pid,
        token,
        successful: true,
        new: vec![],
        known_visible: vec![],
    });
    // A modal surface absent from AXWindows must not trigger a new scan on
    // every mouse event after the previous inventory request has completed.
    while app_rx.try_recv().is_ok() {}
    reactor.handle_event(Event::MouseMoved(wsid));
    assert!(app_rx.try_recv().is_err());
    reactor.handle_event(Event::MouseMoved(WindowServerId::new(911)));
    reactor.handle_event(Event::MouseMoved(wsid));
    assert!(matches!(
        app_rx.try_recv(),
        Ok((_, Request::RefreshWindowInventory(_)))
    ));
}

#[test]
fn mouse_over_current_focus_skips_space_queries() {
    let (mut reactor, window, wsid, space, _, _) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, window));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, window));
    let _ = reactor
        .main_window_tracker
        .handle_event(&Event::ApplicationGloballyActivated(window.pid));
    let _ = reactor
        .main_window_tracker
        .handle_event(&Event::WindowServerFocusChanged(window, space));
    assert_eq!(reactor.main_window(), Some(window));
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(window)
    );
    let before = window_server::window_space_query_count();
    for _ in 0..100 {
        reactor.handle_loop_event(Event::MouseMoved(wsid));
    }
    assert_eq!(window_server::window_space_query_count(), before);

    // Actual focus can change without the pointer changing windows.
    let _ = reactor.main_window_tracker.handle_event(&Event::WindowServerFocusChanged(
        WindowId::new(window.pid, 999),
        space,
    ));
    window_server::set_window_spaces_override(wsid, Some(vec![space.get()]));
    reactor.handle_loop_event(Event::MouseMoved(wsid));
    window_server::set_window_spaces_override(wsid, None);
    assert_eq!(window_server::window_space_query_count(), before + 1);
}

#[test]
fn mouse_raise_queries_order_only_when_it_could_cover_a_floating_window() {
    let (mut reactor, window, wsid, space, _, frame) = reactor_with_window_on_space1();
    let before = window_server::window_order_query_count();
    assert!(reactor.should_raise_on_mouse_over(window, Some(space)));
    assert_eq!(window_server::window_order_query_count(), before);

    let floating = WindowId::new(window.pid, 2);
    let floating_wsid = WindowServerId::new(102);
    let smaller = CGRect::new(CGPoint::new(100.0, 100.0), CGSize::new(300.0, 300.0));
    reactor.add_test_window(floating, floating_wsid, Some(space), smaller);
    reactor.assign_test_window_to_active_workspace(space, floating);
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, floating));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, floating));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(floating));
    reactor.state.windows.window_mut(floating).unwrap().frame_monotonic = smaller;
    window_server::set_space_window_list_for_connection_override(Some(vec![wsid.as_u32()]));
    assert!(reactor.should_raise_on_mouse_over(window, Some(space)));
    window_server::set_space_window_list_for_connection_override(None);
    assert_eq!(window_server::window_order_query_count(), before + 1);

    reactor.state.windows.window_mut(floating).unwrap().frame_monotonic =
        CGRect::new(CGPoint::new(frame.max().x + 100.0, 100.0), smaller.size);
    let before = window_server::window_order_query_count();
    assert!(reactor.should_raise_on_mouse_over(window, Some(space)));
    assert_eq!(window_server::window_order_query_count(), before);
}

#[test]
fn focus_follows_mouse_raise_is_quiet_so_stale_main_window_cannot_switch_workspace() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let window = WindowId::new(1, 1);
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.config.settings.focus_follows_mouse = true;
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::MouseMoved(reactor.test_window_server_id(window)));
    let (_, raise_manager::Event::MouseRaiseRequest(request, _)) = raise_rx.try_recv().unwrap()
    else {
        panic!("expected quiet mouse raise");
    };
    assert_eq!(request.focus_window, Some((window, None)));
    assert_eq!(request.focus_quiet, Quiet::Yes);
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(window)
    );
    assert_eq!(reactor.layout_calculations.len(), before);
}

#[test]
fn resolved_activation_without_main_window_does_not_choose_arbitrary_app_window() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 2;

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, pid, make_windows(2));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, WindowId::new(pid, 1)));
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: None,
    });
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    reactor.handle_event(Event::ApplicationMainWindowChanged(pid, None, Quiet::No));
    reactor.handle_event(Event::ApplicationActivated(pid, Quiet::No));

    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace_idx(space),
        Some(0)
    );
}

#[test]
fn windows_discovered_does_not_reintroduce_inactive_workspace_window() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));

    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: Some(2),
    });
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);

    reactor.discover_test_windows(1, vec![], vec![WindowId::new(1, 1), WindowId::new(1, 2)]);

    assert_eq!(reactor.test_active_workspace_windows(space), vec![
        WindowId::new(1, 2)
    ]);
}

#[test]
fn workspace_query_uses_authoritative_assignment_after_move() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

    reactor.handle_test_layout_command(LayoutCommand::CreateWorkspace);
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: Some(wid.idx.get()),
    });
    apps.simulate_until_quiet(&mut reactor);

    let workspaces = reactor.test_workspace_ids(space);
    let ws1 = workspaces[0];
    let ws2 = workspaces[1];

    assert_eq!(reactor.test_workspace_for_window(space, wid), Some(ws2));

    let queried = reactor.query_workspaces(Some(space));
    assert_eq!(queried[0].window_count, 0);
    assert_eq!(queried[1].window_count, 1);
    assert_eq!(queried[1].windows[0].id, wid);
    assert_eq!(
        reactor.test_workspace_windows(space, ws1),
        Vec::<WindowId>::new()
    );
    assert_eq!(reactor.test_workspace_windows(space, ws2), vec![wid]);
}

#[test]
fn workspace_query_exposes_scrolling_order_for_inactive_workspace() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let w1 = WindowId::new(1, 1);
    let w2 = WindowId::new(1, 2);
    let w3 = WindowId::new(1, 3);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);

    // The latest window is selected. Moving it left changes topology without changing
    // workspace membership/insertion order.
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Left));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, w2));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);

    let queried = reactor.query_workspaces(Some(space));
    let inactive = &queried[0];
    assert!(!inactive.is_active);
    assert_eq!(
        inactive.focused_window,
        Some(w2),
        "inactive workspace lost remembered focus"
    );
    assert_eq!(
        inactive.windows.iter().map(|window| window.id).collect::<Vec<_>>(),
        vec![w1, w3, w2]
    );
    assert_eq!(
        inactive
            .windows
            .iter()
            .map(|window| window.layout_position.map(|position| (position.column, position.row)))
            .collect::<Vec<_>>(),
        vec![Some((0, 0)), Some((1, 0)), Some((2, 0))]
    );
}

#[test]
fn windows_query_exposes_scrolling_order() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let w1 = WindowId::new(1, 1);
    let w2 = WindowId::new(1, 2);
    let w3 = WindowId::new(1, 3);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);

    // Moving the selected window left changes scroll order without changing the
    // membership order the window store reports.
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Left));
    apps.simulate_until_quiet(&mut reactor);

    let queried = reactor.query_windows(Some(space));
    assert_eq!(queried.iter().map(|window| window.id).collect::<Vec<_>>(), vec![
        w1, w3, w2
    ]);
    assert_eq!(
        queried
            .iter()
            .map(|window| window.layout_position.map(|position| (position.column, position.row)))
            .collect::<Vec<_>>(),
        vec![Some((0, 0)), Some((1, 0)), Some((2, 0))]
    );
}

#[test]
fn per_display_workspace_to_display_moves_contents_to_corresponding_ordinal() {
    let (mut apps, mut reactor, a, b) = two_displays(Default::default());
    let window = WindowId::new(1, 1);
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    let source = reactor.test_workspace_ids(a)[0];
    let target = reactor.test_workspace_ids(b)[0];
    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::MoveWorkspaceToDisplay {
            selector: DisplaySelector::Index(1),
            wrap_around: false,
        },
    )));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(b));
    assert_eq!(reactor.state.windows.workspace_for_window(window), Some(target));
    let ws = reactor.layout_manager.layout_engine.workspaces();
    assert_eq!(ws.active_workspace(a), Some(source));
    assert_eq!(ws.active_workspace(b), Some(target));
    assert!(reactor.layout_manager.layout_engine.is_window_floating(window));
}

#[test]
fn moving_workspace_direction_wrap_is_opt_in() {
    let horizontal = [
        CGRect::new(CGPoint::new(2000., 0.), CGSize::new(1000., 1000.)),
        CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.)),
        CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.)),
    ];
    let vertical = [
        CGRect::new(CGPoint::new(-212., -1049.), CGSize::new(1920., 1049.)),
        CGRect::new(CGPoint::new(0., 34.), CGSize::new(1512., 948.)),
    ];
    for (frames, direction) in [
        (horizontal.as_slice(), Direction::Right),
        (vertical.as_slice(), Direction::Left),
        (vertical.as_slice(), Direction::Right),
    ] {
        let (mut apps, mut reactor) = test_context();
        let spaces: Vec<_> = (1..=frames.len()).map(|id| SpaceId::new(id as _)).collect();
        reactor.handle_event(space_state_event(
            frames.to_vec(),
            spaces.iter().copied().map(Some).collect(),
        ));

        let mut window = make_window(1);
        window.frame = CGRect::new(
            CGPoint::new(frames[0].origin.x + 100., frames[0].origin.y + 100.),
            CGSize::new(400., 400.),
        );
        apps.make_app_and_settle(&mut reactor, 1, vec![window]);
        let moved = WindowId::new(1, 1);

        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::MoveWorkspaceToDisplay {
                selector: DisplaySelector::Direction(direction),
                wrap_around: false,
            },
        )));
        assert_eq!(reactor.assigned_space_for_window_id(moved), Some(spaces[0]));

        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::MoveWorkspaceToDisplay {
                selector: DisplaySelector::Direction(direction),
                wrap_around: true,
            },
        )));
        assert_eq!(reactor.assigned_space_for_window_id(moved), Some(spaces[1]));
        assert_eq!(frame_writes(&mut apps), [(moved, frames[1])]);
    }
}

#[test]
fn reloading_management_rules_rejects_and_readmits_an_existing_window() {
    for claimed in [false, true] {
        let (mut apps, mut reactor) = test_context();
        let space = SpaceId::new(1);
        let screen = shared_left();
        let window = WindowId::new(1, 1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

        let config = reactor.config.clone();
        let mut excluded = config.clone();
        excluded
            .virtual_workspaces
            .app_rules
            .push(crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                manage: Some(false),
                ..Default::default()
            });
        let owner = crate::model::window_store::ClaimOwner(1);
        if claimed {
            reactor
                .claim_window(window, owner, rift_protocol::WindowClaimFlags::empty())
                .unwrap();
        }
        reactor.handle_event(Event::ConfigUpdated(excluded));
        if claimed {
            reactor.release_window(window, owner).unwrap();
        }
        assert!(reactor.state.windows.workspace_for_window(window).is_none());
        assert!(!has_window_in_layout(&mut reactor, space, screen, window));

        reactor.handle_event(Event::ConfigUpdated(config));
        assert!(has_window_in_layout(&mut reactor, space, screen, window));
    }
}

#[test]
fn title_change_reapply_does_not_rebalance_unchanged_layout() {
    let (mut apps, mut reactor) = test_context();
    reactor.config.virtual_workspaces.reapply_app_rules_on_title_change = true;

    let space = SpaceId::new(1);
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(space)]));

    make_active_app_with_count(&mut apps, &mut reactor, 1, 3, Some(WindowId::new(1, 1)));

    assert!(reactor.layout_manager.layout_engine.selected_window(space).is_some());
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Up));
    apps.simulate_until_quiet(&mut reactor);

    let modified = test_layout(&mut reactor, space, full_screen);

    reactor.handle_event(Event::WindowTitleChanged(
        WindowId::new(1, 1),
        "Renamed window".to_string(),
    ));

    assert_eq!(test_layout(&mut reactor, space, full_screen), modified);
}

#[test]
fn title_change_reapply_does_not_rebalance_when_window_stays_floating() {
    let (mut apps, mut reactor) = test_context();
    reactor.config.virtual_workspaces.reapply_app_rules_on_title_change = true;

    let space = SpaceId::new(1);
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(space)]));

    make_active_app_with_count(&mut apps, &mut reactor, 1, 3, Some(WindowId::new(1, 1)));

    assert!(reactor.layout_manager.layout_engine.selected_window(space).is_some());
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Up));
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(WindowId::new(1, 1)));

    let modified = test_layout(&mut reactor, space, full_screen);

    reactor.handle_event(Event::WindowTitleChanged(
        WindowId::new(1, 1),
        "Renamed floating window".to_string(),
    ));

    assert!(reactor.layout_manager.layout_engine.is_window_floating(WindowId::new(1, 1)));
    assert_eq!(test_layout(&mut reactor, space, full_screen), modified);
}

#[test]
fn title_change_rule_moves_window_to_matching_workspace() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        default_workspace_count: 2,
        reapply_app_rules_on_title_change: true,
        app_rules: vec![crate::common::config::AppWorkspaceRule {
            app_id: Some("com.testapp1".into()),
            workspace: Some(WorkspaceSelector::Index(1)),
            title_substring: Some("matched title".into()),
            ..Default::default()
        }],
        ..Default::default()
    };
    let (mut apps, mut reactor) = (Apps::new(), test_reactor_with_workspace_settings(&settings));
    reactor.config.virtual_workspaces = settings;
    let space = SpaceId::new(1);
    let window = WindowId::new(1, 1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.))],
        vec![Some(space)],
    ));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(1), Some(window));

    let initial = reactor.test_workspace_for_window(space, window).unwrap();
    reactor.handle_event(Event::WindowTitleChanged(window, "matched title".into()));

    assert_ne!(reactor.test_workspace_for_window(space, window), Some(initial));
    assert_eq!(
        reactor.test_workspace_for_window(space, window),
        Some(reactor.test_workspace(space, 1))
    );
}

#[test]
fn title_change_non_title_fallback_preserves_manually_moved_workspace() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        default_workspace_count: 3,
        reapply_app_rules_on_title_change: true,
        app_rules: vec![
            crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                workspace: Some(WorkspaceSelector::Index(1)),
                ..Default::default()
            },
            crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                workspace: Some(WorkspaceSelector::Index(1)),
                title_substring: Some("btop".into()),
                size: Some(crate::common::config::AppRuleSize { w: Some(80.0), h: None }),
                ..Default::default()
            },
        ],
        ..Default::default()
    };
    let (mut apps, mut reactor) = (Apps::new(), test_reactor_with_workspace_settings(&settings));
    reactor.config.virtual_workspaces = settings;
    let space = SpaceId::new(1);
    let window = WindowId::new(1, 1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.))],
        vec![Some(space)],
    ));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(1), Some(window));

    let manually_selected = reactor.test_workspace(space, 2);
    assert!(
        reactor
            .layout_manager
            .layout_engine
            .workspaces_mut()
            .assign_window_to_workspace(
                &mut reactor.state.windows,
                space,
                window,
                manually_selected,
            )
    );

    reactor.handle_event(Event::WindowTitleChanged(window, "ordinary shell".into()));

    assert_eq!(
        reactor.test_workspace_for_window(space, window),
        Some(manually_selected)
    );
}

#[test]
fn rediscovering_an_unchanged_inventory_does_not_raise_or_refocus() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        app_rules: vec![crate::common::config::AppWorkspaceRule {
            app_id: Some("com.testapp1".into()),
            workspace: Some(WorkspaceSelector::Index(0)),
            focus: true,
            ..Default::default()
        }],
        ..Default::default()
    };
    let (mut apps, mut reactor) = (Apps::new(), test_reactor_with_workspace_settings(&settings));
    reactor.config.virtual_workspaces = settings;
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let focused = WindowId::new(1, 2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(focused));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Stack,
    });
    apps.simulate_until_quiet(&mut reactor);
    while raise_manager_rx.try_recv().is_ok() {}
    let _ = apps.requests();
    let focused_before = reactor.layout_manager.layout_engine.focused_window();
    let windows_before = reactor.test_active_workspace_windows(space);

    reactor.handle_event(Event::WindowInvalidated(
        WindowId::new(1, 99),
        super::WindowInvalidationSource::AxDestroyedNotification,
    ));
    let token = apps
        .requests()
        .into_iter()
        .find_map(|request| match request {
            Request::RefreshWindowInventory(token) => Some(token),
            _ => None,
        })
        .expect("an invalidated element requests an inventory refresh");

    reactor.handle_event(Event::WindowsDiscovered {
        pid: 1,
        token,
        successful: true,
        new: vec![
            (WindowId::new(1, 1), make_window(1)),
            (WindowId::new(1, 2), make_window(2)),
        ],
        known_visible: vec![WindowId::new(1, 1), WindowId::new(1, 2)],
    });
    apps.simulate_until_quiet(&mut reactor);

    let mut raises = vec![];
    while let Ok(event) = raise_manager_rx.try_recv() {
        raises.push(event);
    }
    assert!(
        raises.is_empty(),
        "an inventory that changed nothing must not raise or refocus: {raises:?}"
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.focused_window(),
        focused_before
    );
    assert_eq!(reactor.test_active_workspace_windows(space), windows_before);
}
#[test]
fn menu_open_state_is_cleared_when_owner_deactivates() {
    let mut reactor = test_reactor();
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);

    reactor.handle_event(Event::MenuOpened(1));
    let disable = input_rx.try_recv().expect("menu-open should update event tap").1;
    assert!(matches!(
        disable,
        crate::actor::input::Request::SetFocusFollowsMouseEnabled(false)
    ));
    assert_eq!(reactor.menu_manager.menu_state, MenuState::Open(1));

    reactor.handle_event(Event::ApplicationDeactivated(1));
    let enable = input_rx
        .try_recv()
        .expect("app deactivation should re-enable focus-follows-mouse")
        .1;
    assert!(matches!(
        enable,
        crate::actor::input::Request::SetFocusFollowsMouseEnabled(true)
    ));
    assert_eq!(reactor.menu_manager.menu_state, MenuState::Closed);
}

#[test]
fn stale_menu_open_state_is_cleared_when_other_app_activates() {
    let mut reactor = test_reactor();
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);

    reactor.handle_event(Event::MenuOpened(1));
    let _ = input_rx.try_recv().expect("menu-open should update event tap");
    assert_eq!(reactor.menu_manager.menu_state, MenuState::Open(1));

    reactor.handle_event(Event::ApplicationGloballyActivated(2));
    let enable = input_rx
        .try_recv()
        .expect("activation of another app should clear stale menu state")
        .1;
    assert!(matches!(
        enable,
        crate::actor::input::Request::SetFocusFollowsMouseEnabled(true)
    ));
    assert_eq!(reactor.menu_manager.menu_state, MenuState::Closed);
}

#[test]
fn same_app_focus_change_hides_mouse_and_window_server_confirmation_reasserts_it() {
    let (mut apps, mut reactor) = test_context();
    let (input_tx, mut input_rx) = actor::channel();
    reactor.communication_manager.input_tx = Some(input_tx);

    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let first = WindowId::new(1, 1);
    let second = WindowId::new(1, 2);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(2));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, first));
    while input_rx.try_recv().is_ok() {}

    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, second));

    let request = input_rx.try_recv().expect("same-app focus change should hide mouse").1;
    assert!(matches!(request, crate::actor::input::Request::HideOnFocus));

    reactor.handle_event(Event::WindowServerFocusChanged(second, space));

    let request = input_rx
        .try_recv()
        .expect("WindowServer focus confirmation should reassert hidden mouse")
        .1;
    assert!(matches!(request, crate::actor::input::Request::EnforceHidden));
}

#[test]
fn it_retains_windows_without_server_ids_after_login_visibility_failure() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(space)]));

    let window = WindowInfo {
        has_native_tabs: false,
        is_standard: true,
        is_root: true,
        is_minimized: false,
        is_resizable: true,
        min_size: None,
        max_size: None,
        title: "NoServerId".to_string(),
        frame: CGRect::new(CGPoint::new(50., 50.), CGSize::new(400., 400.)),
        sys_id: None,
        bundle_id: None,
        path: None,
        ax_role: None,
        ax_subrole: None,
    };

    reactor.handle_events(apps.make_app_with_opts(
        1,
        vec![window],
        Some(WindowId::new(1, 1)),
        true,
        false,
    ));
    apps.simulate_until_quiet(&mut reactor);

    reactor.handle_event(space_state_event(vec![full_screen], vec![None]));

    // Simulate a native fullscreen transition: space temporarily becomes a fullscreen
    // space id (reactor suppresses it to None), then returns to the original space.
    let fullscreen_space = SpaceId::new(0x400000000 + space.get());
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(
        fullscreen_space,
    )]));

    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(space)]));

    loop {
        let requests = apps.requests();
        if requests.is_empty() {
            break;
        }

        let mut other_requests = Vec::new();
        for request in requests {
            match request {
                Request::RefreshWindowInventory(_) => {
                    reactor.discover_test_windows(1, vec![], vec![]);
                }
                other => other_requests.push(other),
            }
        }

        if !other_requests.is_empty() {
            let events = apps.simulate_events_for_requests(other_requests);
            for event in events {
                reactor.handle_event(event);
            }
        }
    }
}

#[test]
fn changed_layout_retargets_window_already_at_new_position_during_animation() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1512., 982.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    apps.requests();
    let (tx, rx) = super::animation::AnimationSender::channel();
    reactor.animation_tx = Some(tx);
    reactor.config.settings.animate = true;
    let mut manager = super::animation::AnimationManager::new();
    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);
    let frame = |x| CGRect::new(CGPoint::new(x, 38.), CGSize::new(1284., 944.));

    assert!({
        let bounds = super::animation::scrolling_bounds(&reactor, space);
        super::animation::AnimationManager::apply_layout(
            &mut reactor,
            space,
            &[(left, frame(228.)), (right, frame(1284.))],
            Presentation::Animated,
            None,
            bounds,
        )
    });
    manager.handle_message(rx.commands.try_recv().unwrap());
    let wsid = reactor.state.windows.window(right).unwrap().info.sys_id.unwrap();
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    // An intermediate AX frame can coincide with the next layout's target.
    reactor.handle_event(Event::WindowFrameChanged(
        right,
        frame(228.),
        Some(txid),
        Requested(true),
        Some(MouseState::Up),
    ));
    assert!(
        reactor
            .state
            .windows
            .window(right)
            .unwrap()
            .frame_monotonic
            .same_as(frame(228.))
    );
    assert!({
        let bounds = super::animation::scrolling_bounds(&reactor, space);
        super::animation::AnimationManager::apply_layout(
            &mut reactor,
            space,
            &[(left, frame(-1056.)), (right, frame(228.))],
            Presentation::Animated,
            None,
            bounds,
        )
    });
    manager.handle_message(rx.commands.try_recv().unwrap());
    apps.requests();
    manager.tick_at(std::time::Instant::now() + std::time::Duration::from_secs(1));
    let final_frame = apps
        .requests()
        .into_iter()
        .filter_map(|request| match request {
            Request::InteractiveFramesPending(queue) => {
                let mut target = None;
                queue.drain_with(|wid, frame, _, _, _, _, _| {
                    if wid == right {
                        target = Some(frame);
                    }
                });
                target
            }
            _ => None,
        })
        .last()
        .expect("right window animation must finish");
    assert!(
        final_frame.same_as(frame(228.)),
        "stale animation left a gap: {final_frame:?}"
    );
}

#[test]
fn animated_layout_handles_windows_without_server_ids() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.))],
        vec![Some(space)],
    ));

    let mut window = make_window(1);
    window.sys_id = None;
    window.frame = CGRect::new(CGPoint::new(50., 50.), CGSize::new(400., 400.));

    reactor.handle_events(apps.make_app_with_opts(
        1,
        vec![window],
        Some(WindowId::new(1, 1)),
        true,
        false,
    ));
    apps.requests();

    let target = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    assert!({
        let bounds = super::animation::scrolling_bounds(&reactor, space);
        super::animation::AnimationManager::apply_layout(
            &mut reactor,
            space,
            &[(WindowId::new(1, 1), target)],
            Presentation::Resize,
            None,
            bounds,
        )
    });

    let requests = apps.requests();
    assert!(
        requests.iter().any(|request| matches!(request, Request::SetWindowFrames(..))),
        "expected layout to still request a frame update without a server id: {requests:?}"
    );
}

#[test]
fn display_index_selector_uses_physical_left_to_right_order() {
    let mut reactor = test_reactor();
    let right = CGRect::new(CGPoint::new(200000., 0.), CGSize::new(1000., 1000.));
    let left = CGRect::new(CGPoint::new(100000., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![right, left], vec![
        Some(SpaceId::new(1)),
        Some(SpaceId::new(2)),
    ]));

    let selected = reactor
        .screen_for_selector(&DisplaySelector::Index(0), None)
        .expect("expected display index 0 to resolve");

    assert_eq!(selected.frame, left);
}

#[test]
fn authoritative_active_window_snapshot_reassigns_window_across_active_displays() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, _screen2) =
        reactor_with_window_on_space1_two_displays();

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space1));

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![(wsid, Some(space2))],
            false,
            &[],
        )
    });

    assert_eq!(
        reactor.state.windows.window_server_space(wsid),
        Some(space2),
        "authoritative active-space membership should update the tracked native space"
    );
    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "authoritative active-space membership should reassign the window to the new display"
    );
}

#[test]
fn native_snapshot_omission_preserves_live_ax_window_layout() {
    let (mut apps, mut reactor) = test_context();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid: pid_t = 42;
    let moved = WindowId::new(pid, 1);
    let retained = WindowId::new(pid, 2);
    let moved_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 1);
    let retained_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, pid, make_windows(2));

    assert!(has_window_in_layout(&mut reactor, space, frame, moved));
    assert!(has_window_in_layout(&mut reactor, space, frame, retained));
    reactor.mark_test_window_visible_in_space(moved_wsid, space);
    reactor.mark_test_window_visible_in_space(retained_wsid, space);
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![(retained_wsid, Some(space))],
            false,
            &[],
        )
    });

    assert!(
        has_window_in_layout(&mut reactor, space, frame, moved),
        "native ordering absence alone must not remove a valid AX window from layout"
    );
    assert!(
        !reactor.state.windows.is_window_visible(moved_wsid),
        "authoritative snapshot reconcile should clear visible state for missing windows"
    );
    assert!(has_window_in_layout(&mut reactor, space, frame, retained));
}

#[test]
fn authoritative_active_window_snapshot_reassigns_missing_window_to_inactive_space() {
    let (mut apps, mut reactor) = test_context();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let active_space = SpaceId::new(1);
    let inactive_space = SpaceId::new(2);
    let pid: pid_t = 43;
    let moved = WindowId::new(pid, 1);
    let retained = WindowId::new(pid, 2);
    let moved_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 1);
    let retained_wsid = WindowServerId::new((pid as u32).saturating_mul(10_000) + 2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(active_space)]));
    apps.make_app_and_settle(&mut reactor, pid, make_windows(2));

    reactor.mark_test_window_visible_in_space(moved_wsid, active_space);
    reactor.mark_test_window_visible_in_space(retained_wsid, active_space);
    crate::sys::window_server::set_window_spaces_override(
        moved_wsid,
        Some(vec![inactive_space.get()]),
    );

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![(retained_wsid, Some(active_space))],
            false,
            &[],
        )
    });

    crate::sys::window_server::set_window_spaces_override(moved_wsid, None);

    assert_eq!(
        reactor.assigned_space_for_window_id(moved),
        Some(inactive_space),
        "missing active-space windows should migrate to their actual inactive native space"
    );
    assert!(
        reactor.test_workspace_for_window(active_space, moved).is_none(),
        "window should no longer belong to the old active native space"
    );
    assert!(
        reactor.test_workspace_for_window(inactive_space, moved).is_some(),
        "window should now belong to the inactive native space that WindowServer reports"
    );
    assert!(
        !has_window_in_layout(&mut reactor, active_space, frame, moved),
        "window moved onto an inactive native space must be removed from the active layout"
    );
    assert!(has_window_in_layout(&mut reactor, active_space, frame, retained));
    assert_eq!(
        reactor.assigned_space_for_window_id(retained),
        Some(active_space),
        "other visible windows on the active space must remain untouched"
    );
}

#[test]
fn membership_change_is_not_ignored_by_command_space_only_short_circuit() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));

    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
    crate::sys::window_server::set_space_window_list_for_space_override(space1.get(), Some(vec![]));
    crate::sys::window_server::set_space_window_list_for_space_override(
        space2.get(),
        Some(vec![wsid.as_u32()]),
    );

    reactor.handle_event(space_state_event_with(
        vec![screen1, screen2],
        vec![Some(space1), Some(space2)],
        |state| {
            state.active_window_spaces.insert(wsid, space2);
            state.membership_complete = true;
        },
    ));

    crate::sys::window_server::set_window_spaces_override(wsid, None);
    crate::sys::window_server::set_space_window_list_for_space_override(space1.get(), None);
    crate::sys::window_server::set_space_window_list_for_space_override(space2.get(), None);

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "membership change should still be processed even when the forwarded screens snapshot is unchanged"
    );
    assert_eq!(reactor.state.windows.window_server_space(wsid), Some(space2));
}

#[test]
fn forwarded_space_state_does_not_clear_existing_fullscreen_tracks_when_snapshot_has_none() {
    let mut reactor = test_reactor();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let tracked_user_space = SpaceId::new(1);
    let current_space = SpaceId::new(2);
    let fullscreen_space = SpaceId::new(0x400000001);
    let window_id = WindowId::new(42, 1);

    let tracked_workspace = reactor.test_workspace(tracked_user_space, 0);
    assert!(reactor.assign_test_window_to_workspace(
        tracked_user_space,
        window_id,
        tracked_workspace
    ));
    let _ = reactor.state.windows.suspend_window_to_native_fullscreen(
        window_id,
        Some(WindowServerId::new(1)),
        Some(tracked_user_space),
        fullscreen_space,
        NativeFullscreenTransition::Suspended,
    );

    reactor.handle_event(space_state_event(vec![frame], vec![Some(current_space)]));

    assert!(
        reactor
            .state
            .windows
            .native_fullscreen_record_for_window(window_id)
            .is_some_and(|record| record.fullscreen_space == fullscreen_space),
        "empty forwarded fullscreen state must not clear existing fullscreen exit tracking"
    );
}

#[test]
fn non_active_workspace_windows_remain_hidden_even_if_frame_no_longer_matches_corner_geometry() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

    let wsid = reactor.test_window_server_id(wid);
    let workspaces = reactor.test_workspace_ids(space);
    let inactive_workspace = workspaces[0];
    let active_workspace = workspaces[1];

    assert!(reactor.set_test_active_workspace(space, active_workspace));
    assert!(reactor.assign_test_window_to_workspace(space, wid, inactive_workspace));

    if let Some(window) = reactor.state.windows.window_mut(wid) {
        window.frame_monotonic = CGRect::new(CGPoint::new(200.0, 200.0), CGSize::new(400.0, 400.0));
    }

    assert_eq!(
        reactor.hidden_assigned_space_for_window_id(wid),
        Some(space),
        "workspace-hidden status should follow Rift's workspace assignment, not stale corner geometry"
    );
    assert_eq!(
        reactor.geometry_space_for_window(
            &CGRect::new(CGPoint::new(200.0, 200.0), CGSize::new(400.0, 400.0)),
            Some(wsid),
        ),
        Some(space),
        "topology changes can leave hidden windows at stale coordinates; they must still resolve to their assigned space"
    );
}

#[test]
fn normal_macos_space_switch_does_not_arm_topology_relayout() {
    let mut reactor = test_reactor();

    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1280., 800.));
    let right = CGRect::new(CGPoint::new(1280., 0.), CGSize::new(1280., 800.));

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(SpaceId::new(11)),
        Some(SpaceId::new(22)),
    ]));
    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(SpaceId::new(111)),
        Some(SpaceId::new(222)),
    ]));
    assert_eq!(
        reactor.raw_spaces_for_current_screens(),
        vec![Some(SpaceId::new(111)), Some(SpaceId::new(222))],
        "Screen state should still advance to the newly active macOS spaces"
    );
    assert!(reactor.is_space_active(SpaceId::new(111)));
    assert!(reactor.is_space_active(SpaceId::new(222)));
}

#[test]
fn fullscreen_space_in_screen_params_does_not_trigger_topology_relayout() {
    let mut reactor = test_reactor();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1280., 800.));
    let user_space = SpaceId::new(11);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let display_uuid = "11111111-1111-1111-1111-111111111111".to_string();
    let screens_for = |space: SpaceId| -> Vec<ScreenInfo> {
        vec![ScreenInfo {
            is_builtin: false,
            backing_scale: 1.0,
            id: crate::sys::screen::ScreenId::new(0),
            frame,
            space: Some(space),
            display_uuid: display_uuid.clone(),
            name: None,
        }]
    };

    reactor.handle_event(space_state_event_from_screens(screens_for(user_space)));
    assert_eq!(
        reactor.layout_manager.layout_engine.last_space_for_display_uuid(&display_uuid),
        Some(user_space)
    );

    reactor.space_state.fullscreen_spaces.insert(fullscreen_space);
    reactor.handle_event(space_state_event_from_screens(
        screens_for(user_space)
            .into_iter()
            .map(|mut screen| {
                screen.space = None;
                screen
            })
            .collect(),
    ));
    assert_eq!(
        reactor.layout_manager.layout_engine.last_space_for_display_uuid(&display_uuid),
        Some(user_space),
        "fullscreen spaces should not replace display->user-space history"
    );

    reactor.handle_event(space_state_event_from_screens(screens_for(user_space)));
    assert_eq!(
        reactor.layout_manager.layout_engine.last_space_for_display_uuid(&display_uuid),
        Some(user_space)
    );
}

#[test]
fn fullscreen_transition_preserves_other_display_space() {
    let mut reactor = test_reactor();

    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let left_space_2 = SpaceId::new(12);
    let right_space_1 = SpaceId::new(21);
    let right_fullscreen = SpaceId::new(0x400000000 + right_space_1.get());

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space_2),
        Some(right_space_1),
    ]));
    reactor.space_state.fullscreen_spaces.insert(right_fullscreen);

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space_2),
        None,
    ]));

    assert_eq!(
        reactor.raw_spaces_for_current_screens(),
        vec![Some(left_space_2), None],
        "fullscreen transitions on one display must not accept a transient user-space change on another display"
    );
}

#[test]
fn user_space_switch_is_allowed_while_other_display_already_fullscreen() {
    let mut reactor = test_reactor();

    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let left_space_2 = SpaceId::new(12);
    let left_space_1 = SpaceId::new(11);
    let right_space_1 = SpaceId::new(21);
    let right_fullscreen = SpaceId::new(0x400000000 + right_space_1.get());

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space_2),
        Some(right_space_1),
    ]));
    reactor.space_state.fullscreen_spaces.insert(right_fullscreen);
    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space_2),
        None,
    ]));

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(left_space_1),
        None,
    ]));

    assert_eq!(
        reactor.raw_spaces_for_current_screens(),
        vec![Some(left_space_1), None],
        "Once another display is already fullscreen, user space switches on this display should still be accepted"
    );
}

#[test]
fn fullscreen_screen_params_preserves_window_layout() {
    // Regression test for #308: waking from sleep while a fullscreen video is
    // active should not wipe workspace assignments.
    let (mut apps, mut reactor) = test_context();

    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));

    // Set up a display with a user space and some windows.
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(user_space)]));
    make_active_app_with_count(&mut apps, &mut reactor, 1, 3, Some(WindowId::new(1, 1)));

    // Rearrange layout so we can detect if it gets reset.
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Up));
    apps.simulate_until_quiet(&mut reactor);
    let layout_before = test_layout(&mut reactor, user_space, full_screen);

    // Simulate sleep/wake while fullscreen: ScreenParametersChanged arrives
    // with the fullscreen space id.
    reactor.space_state.fullscreen_spaces.insert(fullscreen_space);
    reactor.handle_event(space_state_event_from_screens(vec![ScreenInfo {
        is_builtin: false,
        backing_scale: 1.0,
        id: crate::sys::screen::ScreenId::new(0),
        frame: full_screen,
        space: None,
        display_uuid: "test-display-0".to_string(),
        name: None,
    }]));
    apps.simulate_until_quiet(&mut reactor);

    // The fullscreen space must not become the active space for the screen.
    assert_eq!(
        reactor.space_state.screens[0].space, None,
        "fullscreen space should be nulled out, not stored as screen space"
    );

    // Return to user space (simulates exiting fullscreen).
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(user_space)]));
    apps.simulate_until_quiet(&mut reactor);

    let layout_after = test_layout(&mut reactor, user_space, full_screen);
    assert_eq!(
        layout_before, layout_after,
        "Window layout on user space must be preserved across fullscreen ScreenParametersChanged"
    );
}

fn fullscreen_startup_fixture(
    with_app_rule: bool,
    preserve_workspace: bool,
) -> (
    Reactor,
    WindowId,
    SpaceId,
    crate::model::virtual_workspace::VirtualWorkspaceId,
    crate::model::virtual_workspace::VirtualWorkspaceId,
) {
    let mut workspace_cfg = crate::common::config::VirtualWorkspaceSettings {
        default_workspace_count: 2,
        ..crate::common::config::VirtualWorkspaceSettings::default()
    };
    if with_app_rule {
        workspace_cfg.app_rules = vec![crate::common::config::AppWorkspaceRule {
            app_id: Some("com.testapp1".to_string()),
            workspace: Some(crate::common::config::WorkspaceSelector::Index(1)),
            floating: false,
            position: None,
            size: None,
            focus: false,
            manage: Some(true),
            app_name: None,
            title_regex: None,
            title_substring: None,
            ax_role: None,
            ax_subrole: None,
            window_tags: None,
            only_first_window: false,
        }];
    }

    let mut reactor = test_reactor_with_workspace_settings(&workspace_cfg);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let pid = 1;
    let wid = WindowId::new(pid, 1);
    let wsid = WindowServerId::new(10_001);
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());

    reactor.handle_event(fullscreen_startup_space_state(
        screen,
        "test-display-0".to_string(),
        user_space,
        fullscreen_space,
    ));
    reactor.add_test_app_with_info(pid, "com.testapp1", "TestApp1");

    let workspaces = reactor.test_workspace_ids(user_space);
    let default_workspace = workspaces[0];
    let secondary_workspace = workspaces[1];
    if preserve_workspace {
        assert!(reactor.assign_test_window_to_workspace(user_space, wid, secondary_workspace));
    }

    reactor.track_test_window_server_info(wsid, pid, screen);
    reactor.state.windows.set_window_server_space(wsid, Some(user_space));
    reactor.discover_test_windows(
        pid,
        vec![(
            wid,
            make_window_info(screen, Some(wsid), "Window", Some("com.testapp1")),
        )],
        vec![wid],
    );

    (reactor, wid, user_space, default_workspace, secondary_workspace)
}

fn rekey_window(reactor: &mut Reactor, old_wid: WindowId, new_wid: WindowId) {
    let old_info = reactor
        .state
        .windows
        .window(old_wid)
        .expect("old window should exist before rekey")
        .info
        .clone();
    reactor.discover_test_windows(
        old_wid.pid,
        vec![(new_wid, WindowInfo {
            sys_id: old_info.sys_id,
            ..old_info
        })],
        vec![new_wid],
    );
}

#[test]
fn fullscreen_startup_applies_app_rules_to_hidden_user_space_windows() {
    let (reactor, wid, user_space, _default_workspace, target_workspace) =
        fullscreen_startup_fixture(true, false);

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(user_space));
    assert_eq!(
        reactor.test_workspace_for_window(user_space, wid),
        Some(target_workspace),
        "fullscreen startup should still apply app rules to the hidden user-space window"
    );
}

#[test]
fn fullscreen_startup_discovery_preserves_existing_hidden_assignment_without_app_rules() {
    let (reactor, wid, user_space, default_workspace, secondary_workspace) =
        fullscreen_startup_fixture(false, true);

    assert_ne!(secondary_workspace, default_workspace);
    assert_eq!(
        reactor.test_workspace_for_window(user_space, wid),
        Some(secondary_workspace),
        "fullscreen startup discovery must preserve the existing hidden assignment instead of defaulting it"
    );
}

// Helper: check whether any window owned by `pid` appears in the layout tree for `space`.
fn has_window_in_layout(
    reactor: &mut Reactor,
    space: SpaceId,
    screen: CGRect,
    wid: WindowId,
) -> bool {
    test_layout(reactor, space, screen).iter().any(|(window, _)| *window == wid)
}

fn test_layout(reactor: &mut Reactor, space: SpaceId, screen: CGRect) -> Vec<(WindowId, CGRect)> {
    let gaps = reactor.config.settings.layout.gaps.clone();
    reactor
        .layout_manager
        .layout_engine
        .calculate_layout(space, screen, &gaps, Default::default())
}

fn make_active_app(
    apps: &mut Apps,
    reactor: &mut Reactor,
    pid: pid_t,
    windows: Vec<WindowInfo>,
    main_window: Option<WindowId>,
) {
    reactor.handle_events(apps.make_app_with_opts(pid, windows, main_window, true, true));
    reactor.handle_event(Event::ApplicationGloballyActivated(pid));
    apps.simulate_until_quiet(reactor);
}

fn make_active_app_with_count(
    apps: &mut Apps,
    reactor: &mut Reactor,
    pid: pid_t,
    window_count: usize,
    main_window: Option<WindowId>,
) {
    make_active_app(apps, reactor, pid, make_windows(window_count), main_window);
}

#[test]
fn discovery_minimize_transition_removes_window_from_layout() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

    assert!(has_window_in_layout(&mut reactor, space, screen, wid));

    reactor.discover_test_windows(
        1,
        vec![(wid, WindowInfo {
            is_minimized: true,
            ..make_window(1)
        })],
        vec![],
    );

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, wid),
        "minimized window must be removed from layout when discovery reports it minimized"
    );
    assert!(
        reactor.state.windows.window(wid).is_some_and(|window| window.info.is_minimized),
        "reactor state must keep the window marked minimized"
    );
}

#[test]
fn discovery_restore_transition_readds_window_to_layout() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let mut windows = make_windows(1);
    windows[0].is_minimized = true;

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, windows);

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, wid),
        "startup-minimized window must not be inserted into layout"
    );

    reactor.discover_test_windows(1, vec![(wid, make_window(1))], vec![wid]);

    assert!(
        has_window_in_layout(&mut reactor, space, screen, wid),
        "restored window must return to layout when discovery reports it visible again"
    );
    assert!(
        reactor
            .state
            .windows
            .window(wid)
            .is_some_and(|window| !window.info.is_minimized),
        "reactor state must clear the minimized flag after restore"
    );
}

#[test]
fn discovery_manageability_loss_removes_window_from_layout() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

    assert!(has_window_in_layout(&mut reactor, space, screen, wid));

    reactor.discover_test_windows(
        1,
        vec![(wid, WindowInfo {
            is_root: false,
            ..make_window(1)
        })],
        vec![wid],
    );

    assert!(
        !has_window_in_layout(&mut reactor, space, screen, wid),
        "window must be removed from layout when discovery marks it unmanageable"
    );
    assert!(
        reactor.state.windows.window(wid).is_some_and(|window| !window.is_manageable),
        "reactor state must keep the window marked unmanageable"
    );
}

#[test]
fn unfullscreen_restores_window_tracking() {
    let (mut apps, mut reactor) = test_context();

    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let full_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));

    // Set up a display with a user space and some windows.
    reactor.handle_event(space_state_event(vec![full_screen], vec![Some(user_space)]));
    make_active_app_with_count(&mut apps, &mut reactor, 1, 1, Some(WindowId::new(1, 1)));

    // Record the window as fullscreened.
    let window_id = WindowId::new(1, 1);
    let _ = reactor.state.windows.suspend_window_to_native_fullscreen(
        window_id,
        Some(WindowServerId::new(1)),
        Some(user_space),
        fullscreen_space,
        NativeFullscreenTransition::Suspended,
    );

    // Transition to fullscreen space.
    reactor.handle_event(space_state_event_with(vec![full_screen], vec![None], |state| {
        state.fullscreen_spaces.insert(fullscreen_space);
    }));
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.state.windows.native_fullscreen_record_for_window(window_id).is_some());

    // Positive destruction, corroborated by an accepted snapshot. Bare omission
    // of an inactive fullscreen Space does not carry this authority.
    reactor.handle_event(space_state_event_with(
        vec![full_screen],
        vec![Some(user_space)],
        |state| {
            state.destroyed_spaces.insert(fullscreen_space);
        },
    ));

    // The reactor should trigger a window inventory request.
    let mut saw_get_visible_windows = false;
    for request in apps.requests() {
        if matches!(request, Request::RefreshWindowInventory(_)) {
            saw_get_visible_windows = true;
        }
    }
    assert!(
        saw_get_visible_windows,
        "Should send window inventory to app on unfullscreen"
    );

    // The fullscreen track should be removed.
    assert!(
        reactor.state.windows.native_fullscreen_record_for_window(window_id).is_none(),
        "Fullscreen track should be removed from space manager"
    );
}

#[test]
fn fullscreen_exit_space_restore_does_not_revive_stale_pre_rekey_window() {
    let (mut reactor, old_wid, wsid, user_space, _other_space, full_screen) =
        reactor_with_window_on_space1();
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let new_wid = WindowId::new(old_wid.pid, 99);

    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    reactor.handle_event(space_state_event(vec![full_screen], vec![None]));
    reactor.state.windows.set_window_server_space(wsid, Some(fullscreen_space));
    rekey_window(&mut reactor, old_wid, new_wid);
    assert!(
        reactor.state.windows.window(old_wid).is_none(),
        "rekey should retire the old AX id before the fullscreen exit snapshot arrives"
    );

    assert!(reactor.state.windows.native_fullscreen_record_for_window(new_wid).is_some());
    reactor.handle_event(space_state_event_with(
        vec![full_screen],
        vec![Some(user_space)],
        |snapshot| {
            snapshot.active_window_spaces.insert(wsid, user_space);
            snapshot.membership_complete = true;
        },
    ));
    assert!(has_window_in_layout(
        &mut reactor,
        user_space,
        full_screen,
        new_wid
    ));
    assert!(reactor.state.windows.native_fullscreen_record_for_window(new_wid).is_none());

    assert!(
        !has_window_in_layout(&mut reactor, user_space, full_screen, old_wid),
        "fullscreen exit must not recreate a stale layout-only ghost for the old AX window id"
    );
}

#[test]
fn unchanged_snapshot_preserves_manual_workspaces_and_does_not_write_frames() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let windows = [WindowId::new(1, 1), WindowId::new(1, 2)];
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: Some(2),
    });
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    apps.simulate_until_quiet(&mut reactor);
    let assignments = windows.map(|wid| reactor.test_workspace_for_window(space, wid));
    assert_ne!(assignments[0], assignments[1]);
    assert_eq!(reactor.test_active_workspace_windows(space), vec![windows[1]]);
    let before = active_container_tree(&reactor, space);
    assert!(apps.requests().is_empty());
    for _ in 0..2 {
        reactor.handle_loop_event(space_state_event(vec![screen], vec![Some(space)]));
        assert_eq!(
            windows.map(|wid| reactor.test_workspace_for_window(space, wid)),
            assignments
        );
        assert_eq!(reactor.test_active_workspace_windows(space), vec![windows[1]]);
        assert_eq!(active_container_tree(&reactor, space), before);
        assert!(
            apps.requests().is_empty(),
            "unchanged snapshots must not rewrite frames or refresh inventory"
        );
    }
}

#[test]
fn recovery_waits_for_fresh_snapshot_and_flushes_inventory_once() {
    for resume in [Event::SystemWoke, Event::SessionDidBecomeActive] {
        let (mut apps, mut reactor) = test_context_with_workspace_count(2);
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let wid = WindowId::new(1, 1);

        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

        let workspaces = reactor.test_workspace_ids(space);
        let secondary_workspace = workspaces[1];

        assert!(reactor.assign_test_window_to_workspace(space, wid, secondary_workspace));
        assert!(reactor.set_test_active_workspace(space, secondary_workspace));

        assert!(apps.requests().is_empty());

        reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        reactor.discover_test_windows(1, vec![], vec![]);
        reactor.handle_event(Event::ApplicationGloballyActivated(1));

        let requests = apps.requests();
        assert!(
            requests
                .iter()
                .all(|request| !matches!(request, Request::RefreshWindowInventory(_))),
            "unstable-topology discovery should defer visible-window enumeration: {requests:?}"
        );
        assert!(
            requests.iter().any(
                |request| matches!(request, Request::ApplicationGloballyActivated(pid) if *pid == 1)
            ),
            "Carbon activation should still be reconciled by the app thread: {requests:?}"
        );
        assert_eq!(
            reactor.test_workspace_for_window(space, wid),
            Some(secondary_workspace),
            "ignored lock-session discovery must not reassign the window back to the default workspace"
        );

        reactor.handle_event(resume);
        assert!(
            apps.requests().is_empty(),
            "recovery should stay quarantined until the spaces actor publishes a fresh recovery snapshot"
        );
        let stale_snapshot = space_state_event_with(vec![screen], vec![Some(space)], |state| {
            state.revision = reactor.space_state.revision - 1
        });
        reactor.handle_event(stale_snapshot);
        assert!(
            apps.requests().is_empty(),
            "an older queued WM snapshot must not release the recovery quarantine"
        );

        let fresh_snapshot = space_state_event_with(vec![screen], vec![Some(space)], |state| {
            state.membership_complete = false
        });
        reactor.handle_event(fresh_snapshot);

        let requests = apps.requests();
        assert_eq!(
            requests
                .into_iter()
                .filter(|request| matches!(request, Request::RefreshWindowInventory(_)))
                .count(),
            1,
            "the first fresh recovery snapshot should flush exactly one deferred visibility refresh"
        );
    }
}

#[test]
fn post_wake_snapshot_replaces_an_inventory_that_never_replied() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 91;
    let (app_tx, mut app_rx) = actor::channel();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.wake-inventory".into()),
            localized_name: Some("Wake Inventory".into()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    reactor.request_window_inventory(pid);
    let (_, Request::RefreshWindowInventory(stale_token)) =
        app_rx.try_recv().expect("the initial inventory should be requested")
    else {
        panic!("expected a window inventory request");
    };

    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::SystemWoke);
    let fresh_snapshot = space_state_event_with(vec![screen], vec![Some(space)], |state| {
        state.membership_complete = false;
        state.should_force_refresh_layout = true;
    });
    reactor.handle_event(fresh_snapshot);

    let (_, Request::RefreshWindowInventory(fresh_token)) = app_rx
        .try_recv()
        .expect("wake recovery must replace an inventory that never replied")
    else {
        panic!("expected a replacement window inventory request");
    };
    assert_ne!(fresh_token.request_id, stale_token.request_id);

    let stale_window = WindowId::new(pid, 1);
    reactor.handle_event(Event::WindowsDiscovered {
        pid,
        token: stale_token,
        successful: true,
        new: vec![(
            stale_window,
            make_window_info(screen, None, "Stale Window", None),
        )],
        known_visible: vec![stale_window],
    });
    assert!(
        !reactor.state.windows.contains_window(stale_window),
        "a late reply from the abandoned request must not mutate recovery state",
    );
    assert_eq!(
        reactor.window_inventory_manager.in_flight.get(&pid),
        Some(&fresh_token),
        "a late stale reply must not clear the replacement request",
    );
    assert!(
        app_rx.try_recv().is_err(),
        "discarding the abandoned reply must not enqueue a third inventory",
    );
}

#[test]
fn ordinary_snapshot_does_not_abandon_current_inventory() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 92;
    let (app_tx, mut app_rx) = actor::channel();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.ordinary-inventory".into()),
            localized_name: Some("Ordinary Inventory".into()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    reactor.request_window_inventory(pid);
    let (_, Request::RefreshWindowInventory(token)) =
        app_rx.try_recv().expect("the initial inventory should be requested")
    else {
        panic!("expected a window inventory request");
    };

    let snapshot = space_state_event_with(vec![screen], vec![Some(space)], |state| {
        // Spaces marks every coherent snapshot as a display-churn acknowledgement,
        // even when no churn is active.
        state.authoritative = true
    });
    reactor.handle_event(snapshot);

    assert_eq!(
        reactor.window_inventory_manager.in_flight.get(&pid),
        Some(&token)
    );
    assert!(
        app_rx.try_recv().is_err(),
        "an ordinary snapshot must not replace an unrelated current inventory",
    );
}

#[test]
fn partial_post_wake_snapshot_preserves_manual_workspace_assignment() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let kept = WindowId::new(1, 1);
    let omitted = WindowId::new(1, 2);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));

    let secondary_workspace = reactor.test_workspace(space, 1);
    assert!(reactor.assign_test_window_to_workspace(space, omitted, secondary_workspace));

    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::SystemWoke);

    let mut fresh_state =
        forwarded_space_state(make_screen_snapshots(vec![screen], vec![Some(space)]));
    fresh_state.membership_complete = false;
    fresh_state
        .active_window_spaces
        .insert(WindowServerId::new(kept.idx.get()), space);
    reactor.handle_event(Event::SpaceStateChanged(fresh_state));

    assert_eq!(
        reactor.test_workspace_for_window(space, omitted),
        Some(secondary_workspace),
        "a partial recovery snapshot must not erase a manual workspace assignment"
    );

    reactor.discover_test_windows(1, vec![], vec![kept, omitted]);

    assert_eq!(
        reactor.test_workspace_for_window(space, omitted),
        Some(secondary_workspace),
        "post-wake discovery without an app rule must retain the manual workspace"
    );
}

#[test]
fn dock_disconnect_between_two_sleeps_preserves_workspace_assignments() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(3);
    let external = CGRect::new(CGPoint::new(0., 0.), CGSize::new(3008., 1692.));
    let internal = CGRect::new(CGPoint::new(3008., 32.), CGSize::new(1728., 1085.));
    let undocked = CGRect::new(CGPoint::new(0., 38.), CGSize::new(2056., 1291.));
    let space = SpaceId::new(1);
    let windows = make_windows(3);
    let ids: Vec<_> = (1..=3).map(|idx| WindowId::new(1, idx)).collect();
    let rediscovered = ids.iter().copied().zip(windows.iter().cloned()).collect::<Vec<_>>();
    reactor.handle_event(space_state_event(vec![external, internal], vec![
        Some(space),
        Some(SpaceId::new(6)),
    ]));
    apps.make_app_and_settle(&mut reactor, 1, windows);
    let workspaces = reactor.test_workspace_ids(space);
    for (&wid, &workspace) in ids.iter().zip(&workspaces) {
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
    }
    assert!(reactor.set_test_active_workspace(space, workspaces[1]));
    apps.requests();

    // The capture wakes briefly after undocking, then sleeps again before unlock.
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::SystemWoke);
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    let mut screens = make_screen_snapshots(vec![undocked], vec![Some(space)]);
    screens[0].display_uuid = "internal-display".into();
    let mut recovered = forwarded_space_state(screens);
    recovered.display_set_changed = true;
    recovered.should_force_refresh_layout = true;
    recovered.membership_complete = false;
    recovered.authoritative = true;
    recovered.resized_spaces.push((space, undocked.size));
    for &wid in &ids {
        recovered.active_window_spaces.insert(reactor.test_window_server_id(wid), space);
    }
    recovered.revision = reactor.space_state.revision - 1;
    reactor.handle_event(Event::SpaceStateChanged(recovered.clone()));
    assert!(
        reactor.refreshes_blocked(),
        "wake must not release the locked-session gate"
    );
    for &wid in &ids {
        reactor.handle_event(Event::WindowInvalidated(
            wid,
            super::WindowInvalidationSource::InvalidUiElement,
        ));
    }
    reactor.discover_test_windows(1, vec![], vec![]);
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::SystemWoke);
    recovered.revision = reactor.space_state.revision - 1;
    reactor.handle_event(Event::SpaceStateChanged(recovered.clone()));
    assert!(reactor.refreshes_blocked());
    reactor.handle_event(Event::SessionDidBecomeActive);
    recovered.display_set_changed = false;
    recovered.resized_spaces.clear();
    recovered.revision = next_test_topology_revision();
    reactor.handle_event(Event::SpaceStateChanged(recovered.clone()));
    assert!(
        reactor.refreshes_blocked(),
        "an inconclusive membership sample keeps the old ownership and revokes writes"
    );
    // The spaces actor keeps resampling until membership is conclusive.
    recovered.membership_complete = true;
    recovered.revision = next_test_topology_revision();
    reactor.handle_event(Event::SpaceStateChanged(recovered));
    assert!(!reactor.refreshes_blocked());
    reactor.discover_test_windows(1, rediscovered, ids.clone());

    for (&wid, &workspace) in ids.iter().zip(&workspaces) {
        assert_eq!(reactor.test_workspace_for_window(space, wid), Some(workspace));
        assert_eq!(reactor.test_workspace_windows(space, workspace), vec![wid]);
    }
    assert_eq!(reactor.test_active_workspace_windows(space), vec![ids[1]]);
}

#[test]
fn ax_invalidation_before_lifecycle_signal_preserves_workspace_assignment() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let secondary_workspace = reactor.test_workspace(space, 1);
    assert!(reactor.assign_test_window_to_workspace(space, wid, secondary_workspace));

    // The issue #456 recordings show this event arriving before loginwindow or
    // any power/session notification, so no lifecycle quarantine is active yet.
    reactor.handle_event(Event::WindowInvalidated(
        wid,
        super::WindowInvalidationSource::InvalidUiElement,
    ));

    assert!(reactor.state.windows.contains_window(wid));
    assert_eq!(
        reactor.test_workspace_for_window(space, wid),
        Some(secondary_workspace),
        "AX invalidation alone must not erase the logical workspace assignment"
    );

    let info = reactor.state.windows.window(wid).unwrap().info.clone();
    reactor.discover_test_windows(1, vec![(wid, info)], vec![wid]);

    assert_eq!(
        reactor.test_workspace_for_window(space, wid),
        Some(secondary_workspace),
        "rediscovering the same WindowServer identity must update it in place"
    );
}

#[test]
fn ax_destroyed_window_stops_consuming_space_until_positive_ax_return() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
    let window = WindowId::new(1, 2);
    let wsid = reactor.test_window_server_id(window);
    let original = test_layout(&mut reactor, space, screen);
    let owner = reactor.state.windows.workspace_for_window(window);
    let windows = (1..=3)
        .map(|idx| {
            let wid = WindowId::new(1, idx);
            (wid, reactor.state.windows.window(wid).unwrap().info.clone())
        })
        .collect();

    reactor.handle_event(Event::WindowInvalidated(
        window,
        super::WindowInvalidationSource::AxDestroyedNotification,
    ));
    assert!(!has_window_in_layout(&mut reactor, space, screen, window));
    assert_eq!(reactor.state.windows.workspace_for_window(window), owner);

    apps.requests();
    // Neither selecting the owning workspace nor a cached native admission may
    // turn an invalid AX identity back into a participating window.
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
    assert!(reactor.state.windows.is_temporarily_unavailable(window));
    assert!(!has_window_in_layout(&mut reactor, space, screen, window));
    assert!(
        apps.requests().iter().all(|request| match request {
            Request::SetWindowFrames(frames, ..) => frames.iter().all(|(wid, _)| *wid != window),
            _ => true,
        }),
        "workspace switches must not write frames to an invalid AX identity"
    );
    window_server_appeared(&mut reactor, wsid, space, SpaceEventKind::User);
    assert!(!has_window_in_layout(&mut reactor, space, screen, window));

    // Capso's AX inventory is empty before WindowHidden arrives: cached native
    // visibility must not re-admit the invalidated AX identity during discovery.
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_discovered_windows(changes, window_discovery::EmitLayoutPayload {
            pid: window.pid,
            known_visible: &[],
            resumed: &HashSet::default(),
            app_info: &None,
            window_spaces: [(window, (Some(space), Some(space)))].into_iter().collect(),
            active_spaces: vec![space],
            focused_window: None,
        })
    });
    assert!(!has_window_in_layout(&mut reactor, space, screen, window));
    reactor.handle_event(Event::WindowServerHidden(wsid));
    reactor.handle_event(Event::WindowServerUnhidden(wsid));
    assert!(!has_window_in_layout(&mut reactor, space, screen, window));

    // AX replacement is still allowed to restore the retained middle slot.
    reactor.discover_test_windows(window.pid, windows, vec![]);
    assert_eq!(test_layout(&mut reactor, space, screen), original);
    // Yab omits its closed settings window from AXWindows while WindowServer
    // still reports a suitable, ordered-out native window. No WindowClosed
    // follows. Retargeted: upstream retires it here, the fork keeps it set
    // aside -- AppKit's `orderOut:` looks exactly the same, and that window
    // comes back (WL-08) -- so it takes no space, and its app quitting or the
    // window server destroying it is what lets it go.
    reactor.handle_event(Event::WindowServerHidden(wsid));
    reactor.handle_event(Event::WindowInvalidated(
        window,
        super::WindowInvalidationSource::StaleAxElement,
    ));
    let retired = reactor.state.windows.inventory_retirements(
        window.pid,
        [WindowId::new(1, 1), WindowId::new(1, 3)],
        |_| false,
        |_, info| crate::model::window_store::InventoryWindowObservation {
            info,
            suitable: Some(true),
            ordered_in: Some(false),
        },
    );
    assert!(retired.is_empty());
    assert!(reactor.state.windows.is_temporarily_unavailable(window));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
    assert_eq!(test_layout(&mut reactor, space, screen).len(), 2);
    reactor.handle_event(Event::WindowClosed(wsid));
    assert!(reactor.state.windows.record(window).is_none());
    assert_eq!(test_layout(&mut reactor, space, screen).len(), 2);
}

#[test]
fn window_server_destroy_after_ax_invalidation_removes_logical_window() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let workspace = reactor.test_workspace(space, 1);
    assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
    let wsid = reactor.test_window_server_id(wid);

    reactor.handle_event(Event::WindowInvalidated(
        wid,
        super::WindowInvalidationSource::InvalidUiElement,
    ));
    assert!(reactor.state.windows.contains_window(wid));

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.handle_event(Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(!reactor.state.windows.contains_window(wid));
    assert_eq!(reactor.test_workspace_for_window(space, wid), None);
}

#[test]
fn closing_ax_invalidated_scrolling_window_returns_to_previous_column() {
    for window_count in [2, 3] {
        assert_scrolling_close_returns_to_previous_column(window_count);
    }
}

fn assert_scrolling_close_returns_to_previous_column(window_count: pid_t) {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let survivor = WindowId::new(window_count - 1, 1);
    let closing = WindowId::new(window_count, 1);
    let scrolling = &mut reactor.config.settings.layout.scrolling;
    scrolling.column_width_ratio = 1.0;
    scrolling.max_column_width_ratio = 1.0;
    scrolling.preserve_window_sizes = false;
    reactor
        .layout_manager
        .layout_engine
        .set_layout_settings(&reactor.config.settings.layout);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    for pid in 1..=window_count {
        let window = WindowId::new(pid, 1);
        make_active_app(&mut apps, &mut reactor, pid, make_windows(1), Some(window));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, window));
        apps.simulate_until_quiet(&mut reactor);
    }

    let visible_frame = apps.windows[&closing].frame;
    assert!(screen.contains(visible_frame.mid()));
    assert!(apps.windows[&survivor].frame.mid().x < screen.origin.x);

    let (sender, receiver) = super::animation::AnimationSender::channel();
    reactor.animation_tx = Some(sender);
    assert!(reactor.arrange_test(false, Some(space)));
    let (raise_tx, mut raises) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;

    let wsid = reactor.test_window_server_id(closing);
    let mut presenter = super::animation::AnimationManager::new();
    for event in [
        Event::WindowInvalidated(closing, super::WindowInvalidationSource::InvalidUiElement),
        Event::WindowClosed(wsid),
    ] {
        reactor.handle_event(event);
        for message in receiver.commands.try_iter() {
            presenter.handle_message(message);
        }
        presenter.tick_at(Instant::now() + Duration::from_secs(2));
        // Apply the frame writes while controlling the close notification order.
        apps.simulate_events();
        assert_eq!(apps.windows[&survivor].frame, visible_frame);
    }

    assert!(reactor.state.windows.record(closing).is_none());
    assert_eq!(next_raise(&mut raises).focus_window.unwrap().0, survivor);
}

#[test]
fn window_closed_removes_logical_window_without_inventory_refresh() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);

    reactor.handle_event(Event::ApplicationGloballyActivated(wid.pid));
    reactor.handle_event(Event::WindowServerFocusChanged(wid, space));
    assert_eq!(reactor.main_window(), Some(wid));

    reactor.handle_event(Event::WindowClosed(wsid));

    assert_eq!(reactor.main_window(), None);
    assert!(reactor.state.windows.record(wid).is_none());
    assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn app_termination_after_ax_invalidation_removes_logical_windows() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 1;
    let wid = WindowId::new(pid, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, pid, make_windows(1));
    let workspace = reactor.test_workspace(space, 1);
    assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));

    reactor.handle_event(Event::WindowInvalidated(
        wid,
        super::WindowInvalidationSource::AxDestroyedNotification,
    ));
    assert!(reactor.state.windows.contains_window(wid));

    reactor.handle_event(Event::ApplicationThreadTerminated(pid));

    assert!(!reactor.state.windows.contains_window(wid));
    assert_eq!(reactor.test_workspace_for_window(space, wid), None);
}

#[test]
fn current_ax_destruction_after_quarantine_release_removes_window() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    assert!(!reactor.refreshes_blocked());
    assert!(has_window_in_layout(&mut reactor, space, screen, wid));
    let wsid = reactor.test_window_server_id(wid);

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.handle_event(Event::WindowDestroyed(wid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.record(wid).is_none());
    assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn ax_destruction_removes_window_on_known_inactive_space_outside_churn() {
    let (mut reactor, wid, wsid, active_space, inactive_space, _frame) =
        reactor_with_window_on_space1();
    let inactive_workspace = reactor.test_workspace(inactive_space, 0);
    assert!(reactor.assign_test_window_to_workspace(inactive_space, wid, inactive_workspace));
    reactor.state.windows.set_window_server_space(wsid, Some(inactive_space));
    reactor.state.windows.mark_window_hidden(wsid);
    assert!(
        reactor
            .authoritative_space_for_window_id(wid)
            .is_some_and(|space| !reactor.is_space_active(space))
    );

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.handle_event(Event::WindowDestroyed(wid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.record(wid).is_none());
    assert_eq!(reactor.test_workspace_for_window(inactive_space, wid), None);
    assert_eq!(reactor.test_workspace_for_window(active_space, wid), None);
}

#[test]
fn ax_destruction_removes_already_minimized_window_outside_churn() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    reactor.handle_event(Event::WindowMinimized(wid));
    assert!(reactor.state.windows.window(wid).unwrap().info.is_minimized);

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.handle_event(Event::WindowDestroyed(wid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.record(wid).is_none());
    assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn repeated_ordered_out_ax_replacement_does_not_accumulate_layout_ghosts() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 1;
    let middle = WindowId::new(pid, 2);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, pid, make_windows(3));
    let middle_info = reactor.state.windows.window(middle).unwrap().info.clone();
    let wsid = reactor.test_window_server_id(middle);
    assert_eq!(test_layout(&mut reactor, space, screen).len(), 3);

    for _ in 0..2 {
        crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowDestroyed(middle));
        crate::sys::window_server::set_window_ordered_in_override(wsid, None);

        assert!(reactor.state.windows.record(middle).is_none());
        assert_eq!(
            test_layout(&mut reactor, space, screen).len(),
            2,
            "ordered-out AX destruction must remove its slot completely",
        );

        reactor.track_test_window_server_info(wsid, pid, middle_info.frame);
        reactor.mark_test_window_visible_in_space(wsid, space);
        reactor.discover_test_windows(pid, vec![(middle, middle_info.clone())], vec![
            WindowId::new(pid, 1),
            middle,
            WindowId::new(pid, 3),
        ]);
        assert_eq!(
            test_layout(&mut reactor, space, screen).len(),
            3,
            "rediscovery must restore exactly one slot",
        );
    }
}

#[test]
fn ax_destruction_removes_ordered_in_window_outside_churn() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    assert!(!reactor.refreshes_blocked());
    assert!(has_window_in_layout(&mut reactor, space, screen, wid));

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(true));
    reactor.handle_event(Event::WindowDestroyed(wid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.record(wid).is_none());
    assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
    assert!(
        apps.requests()
            .iter()
            .all(|request| !matches!(request, Request::RefreshWindowInventory(_))),
        "AX destruction outside churn should not trigger replacement-element polling",
    );
}

#[test]
fn stale_cleanup_preserves_returned_server_identity_before_ax_rekey() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let old_wid = WindowId::new(1, 1);
    let new_wid = WindowId::new(1, 99);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let workspace = reactor.test_workspace_ids(space)[1];
    assert!(reactor.assign_test_window_to_workspace(space, old_wid, workspace));
    assert!(reactor.set_test_active_workspace(space, workspace));
    let wsid = reactor.test_window_server_id(old_wid);

    // Even an explicit negative native observation must not retire an identity
    // returned by this inventory under a replacement AX id.
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    rekey_window(&mut reactor, old_wid, new_wid);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.window(old_wid).is_none());
    assert!(reactor.state.windows.window(new_wid).is_some());
    assert_eq!(reactor.state.windows.tracked_window_id(wsid), Some(new_wid));
    assert_eq!(
        reactor.test_workspace_for_window(space, new_wid),
        Some(workspace)
    );
}

#[test]
fn empty_inventory_retires_last_ordered_out_window_without_cached_visibility() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    reactor.state.windows.mark_window_hidden(wsid);
    assert!(!reactor.state.windows.is_window_visible(wsid));

    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.discover_test_windows(wid.pid, vec![], vec![]);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert!(reactor.state.windows.record(wid).is_none());
    assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn empty_inventory_keeps_window_parked_on_inactive_workspace() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    let workspaces = reactor.test_workspace_ids(space);
    let secondary = workspaces[1];
    assert!(reactor.assign_test_window_to_workspace(space, wid, secondary));

    // A parked window is hidden and can be reported ordered out. During
    // lock/unlock the app inventory can transiently come back empty. An empty
    // inventory must not retire it.
    reactor.state.windows.mark_window_hidden(wsid);
    assert!(!reactor.state.windows.is_window_visible(wsid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.discover_test_windows(wid.pid, vec![], vec![]);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert_eq!(
        reactor.test_workspace_for_window(space, wid),
        Some(secondary),
        "an empty app inventory must not retire a window on a non-active workspace"
    );
    assert!(
        reactor.test_workspace_windows(space, secondary).contains(&wid),
        "the window must stay in its workspace layout"
    );

    // Lock/unlock invalidates the AX identity before the inventory settles.
    // The same omission must not retire the parked window in that state either.
    reactor.handle_event(Event::WindowInvalidated(
        wid,
        super::WindowInvalidationSource::InvalidUiElement,
    ));
    assert!(reactor.state.windows.is_temporarily_unavailable(wid));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    reactor.discover_test_windows(wid.pid, vec![], vec![]);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);

    assert_eq!(
        reactor.test_workspace_for_window(space, wid),
        Some(secondary),
        "AX invalidation must not make an empty inventory retire the parked window"
    );
    assert!(reactor.test_workspace_windows(space, secondary).contains(&wid));
}

#[test]
fn window_hidden_requests_inventory_and_defers_during_display_churn() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);
    let _ = apps.requests();

    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::WindowServerHidden(wsid));
    assert!(reactor.state.windows.contains_window(wid));
    assert!(apps.requests().is_empty());
    assert!(reactor.window_inventory_manager.pending.contains(&wid.pid));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    assert!(
        apps.requests()
            .iter()
            .any(|request| matches!(request, Request::RefreshWindowInventory(_)))
    );
}

#[test]
fn clamshell_sleep_preserves_nested_layout_across_display_replacement() {
    fn without_frames(
        mut node: rift_protocol::ContainerTreeNode,
    ) -> rift_protocol::ContainerTreeNode {
        node.frame = Default::default();
        node.children = node.children.into_iter().map(without_frames).collect();
        node
    }

    fn without_frames_or_node_ids(
        mut node: rift_protocol::ContainerTreeNode,
    ) -> rift_protocol::ContainerTreeNode {
        node.frame = Default::default();
        node.node_id = 0;
        node.children = node.children.into_iter().map(without_frames_or_node_ids).collect();
        node
    }

    let (mut apps, mut reactor) = test_context();
    let external_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(3440., 1409.));
    let internal_screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1728., 1083.));
    let space = SpaceId::new(1);
    let windows = make_windows(4);
    let window_ids: Vec<_> = (1..=4).map(|idx| WindowId::new(1, idx)).collect();
    let rediscovered = window_ids.iter().copied().zip(windows.iter().cloned()).collect::<Vec<_>>();

    apps.make_app_and_settle_on_screen(&mut reactor, external_screen, space, 1, windows);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, window_ids[1]));
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Up));

    let topology_before = reactor
        .query_layout_state(Some(space.get()), None)
        .expect("external-display layout state")
        .container_tree;
    assert!(
        topology_before.children.iter().any(|child| !child.children.is_empty()),
        "test setup must reproduce the nested split/stack topology from the clamshell capture",
    );

    reactor.handle_loop_event(Event::TopologyInvalidated(next_test_topology_revision()));
    for &wid in &window_ids {
        reactor.handle_loop_event(Event::WindowDestroyed(wid));
    }
    reactor.handle_loop_event(Event::SystemWoke);
    reactor.handle_loop_event(Event::SessionDidBecomeActive);
    reactor.handle_loop_event(space_state_event(vec![external_screen], vec![Some(space)]));
    reactor.discover_test_windows(1, rediscovered.clone(), window_ids.clone());
    assert_eq!(
        active_container_tree(&reactor, space),
        topology_before,
        "same-display recovery must retain the modified tree and its node identities",
    );

    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    for wid in &window_ids {
        reactor.handle_event(Event::WindowDestroyed(*wid));
    }

    assert_eq!(
        without_frames(
            reactor
                .query_layout_state(Some(space.get()), None)
                .expect("quarantined layout state")
                .container_tree,
        ),
        without_frames(topology_before.clone()),
        "sleep-time AX destruction must not flatten the nested layout",
    );

    reactor.handle_event(Event::SystemWoke);
    reactor.handle_event(Event::SessionDidBecomeActive);
    let mut screens = make_screen_snapshots(vec![internal_screen], vec![Some(space)]);
    screens[0].display_uuid = "internal-display".to_string();
    let mut recovered = forwarded_space_state(screens);
    recovered.display_set_changed = true;
    recovered.should_force_refresh_layout = true;
    recovered.membership_complete = false;
    recovered.authoritative = true;
    recovered.resized_spaces.push((space, internal_screen.size));
    for wid in &window_ids {
        recovered.active_window_spaces.insert(WindowServerId::new(wid.idx.get()), space);
    }
    reactor.handle_event(Event::SpaceStateChanged(recovered));
    reactor.discover_test_windows(1, rediscovered, window_ids.clone());

    assert_eq!(
        without_frames_or_node_ids(
            reactor
                .query_layout_state(Some(space.get()), None)
                .expect("internal-display layout state")
                .container_tree,
        ),
        without_frames_or_node_ids(topology_before.clone()),
        "clamshell recovery must preserve container nesting, order, selection, and weights",
    );
    assert_eq!(
        test_layout(&mut reactor, space, internal_screen).len(),
        window_ids.len(),
        "every rediscovered window must occupy exactly one layout slot",
    );

    let mut screens = make_screen_snapshots(vec![external_screen], vec![Some(space)]);
    screens[0].display_uuid = "external-display".to_string();
    let mut reconnected = forwarded_space_state(screens);
    reconnected.display_set_changed = true;
    reconnected.should_force_refresh_layout = true;
    reconnected.authoritative = true;
    reconnected.resized_spaces.push((space, external_screen.size));
    for wid in &window_ids {
        reconnected
            .active_window_spaces
            .insert(WindowServerId::new(wid.idx.get()), space);
    }
    reactor.handle_event(Event::SpaceStateChanged(reconnected));

    assert_eq!(
        without_frames(
            reactor
                .query_layout_state(Some(space.get()), None)
                .expect("reconnected external-display layout state")
                .container_tree,
        ),
        without_frames(topology_before),
        "reconnecting a known display size must reactivate the exact saved layout tree",
    );
}

fn native_tab_layout_fixture() -> (Apps, Reactor, CGRect, SpaceId, WindowId, WindowId) {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1200., 900.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    apps.make_app_and_settle(&mut reactor, 2, make_windows(2));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);
    let old = WindowId::new(2, 1);
    let separate = WindowId::new(2, 2);
    reactor.handle_event(Event::ApplicationGloballyActivated(2));
    reactor.handle_event(Event::WindowServerFocusChanged(old, space));
    reactor.handle_test_layout_command(LayoutCommand::ResizeWindowBy { amount: 0.1 });
    apps.simulate_until_quiet(&mut reactor);
    reactor.state.windows.window_mut(separate).unwrap().info.has_native_tabs = true;
    (apps, reactor, screen, space, old, separate)
}

#[test]
fn native_tab_creation_and_close_preserve_layout_slot_and_other_windows() {
    let modes = [
        LayoutMode::Traditional,
        LayoutMode::Bsp,
        LayoutMode::Stack,
        LayoutMode::MasterStack,
        LayoutMode::Scrolling,
        LayoutMode::Floating,
    ];
    // The old tab's window as the window server answers for it once the new
    // tab is in front: still ordered in, ordered out, or gone (`None`), which
    // is what a deselected AppKit tab is in the guest.
    for (mode, departure_first, old_ordered_in) in modes.into_iter().flat_map(|mode| {
        [
            (false, Some(true)),
            (false, Some(false)),
            (true, Some(false)),
            (true, None),
        ]
        .map(|(departure, ordered)| (mode, departure, ordered))
    }) {
        let (mut apps, mut reactor, screen, space, old, separate) = native_tab_layout_fixture();
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode,
        });
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, old));
        let before = test_layout(&mut reactor, space, screen);
        let old_info = reactor.state.windows.window(old).unwrap().info.clone();
        let frame = reactor.state.windows.window(old).unwrap().frame_monotonic;
        let old_wsid = old_info.sys_id.unwrap();
        let new = WindowId::new(2, 3);
        let new_wsid = WindowServerId::new(20_003);
        let mut new_info = old_info.clone();
        new_info.frame = frame;
        new_info.sys_id = Some(new_wsid);
        new_info.has_native_tabs = true;
        window_server::set_window_ordered_in_override(old_wsid, old_ordered_in);
        if departure_first {
            reactor.native_tab_successor = Some((WindowId::new(2, 20_003), frame));
            reactor.handle_event(Event::WindowServerHidden(old_wsid));
            reactor.handle_event(Event::WindowServerDestroyed(
                old_wsid,
                space,
                SpaceEventKind::User,
            ));
            assert_eq!(
                test_layout(&mut reactor, space, screen),
                before,
                "retain the slot while the incoming tab is being discovered"
            );
            reactor.discover_test_windows(2, vec![(new, new_info)], vec![new, separate]);
        } else {
            reactor.handle_event(Event::WindowCreated(
                new,
                new_info,
                Some(WindowServerInfo {
                    id: new_wsid,
                    pid: 2,
                    layer: 0,
                    frame,
                    min_frame: CGSize::ZERO,
                    max_frame: CGSize::ZERO,
                }),
                None,
            ));
            window_server::set_window_ordered_in_override(old_wsid, Some(false));
            reactor.handle_event(Event::WindowServerDestroyed(
                old_wsid,
                space,
                SpaceEventKind::User,
            ));
        }
        window_server::set_window_ordered_in_override(old_wsid, None);
        let expected: Vec<_> = before
            .iter()
            .map(|(wid, frame)| (if *wid == old { new } else { *wid }, *frame))
            .collect();
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            expected,
            "creating a tab must preserve order, widths, selection, and camera position"
        );

        // Closing the new tab returns to the original, now a single-tab window.
        let mut restored = old_info;
        restored.frame = frame;
        restored.has_native_tabs = false;
        reactor.native_tab_successor = Some((WindowId::new(2, old_wsid.as_u32()), frame));
        window_server::set_window_ordered_in_override(new_wsid, Some(false));
        reactor.handle_event(Event::WindowClosed(new_wsid));
        reactor.discover_test_windows(2, vec![(old, restored)], vec![old, separate]);
        window_server::set_window_ordered_in_override(new_wsid, None);
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            before,
            "closing a tab must restore the original identity in the same slot"
        );
        assert!(!reactor.state.windows.contains_window(new));
    }
}

/// AppKit in the guest tears a deselected tab's window-server window down
/// rather than ordering it out, and its windows carry no AX tab group: the
/// only sign of the switch is the destroy, and a window of the same app at the
/// same frame brought forward. The new tab still takes the old one's slot,
/// where the merged build left the slot empty and the tab untiled
/// (window-lifecycle's tab cases).
#[test]
fn a_tab_whose_predecessor_was_torn_down_takes_its_slot() {
    let (mut apps, mut reactor, screen, space, old, separate) = native_tab_layout_fixture();
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Bsp,
    });
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, old));
    let before = test_layout(&mut reactor, space, screen);
    let old_info = reactor.state.windows.window(old).unwrap().info.clone();
    assert!(!old_info.has_native_tabs);
    let frame = reactor.state.windows.window(old).unwrap().frame_monotonic;
    let old_wsid = old_info.sys_id.unwrap();
    let new = WindowId::new(2, 3);
    let new_wsid = WindowServerId::new(20_003);
    let mut new_info = old_info.clone();
    new_info.frame = frame;
    new_info.sys_id = Some(new_wsid);

    window_server::set_window_ordered_in_override(old_wsid, Some(false));
    reactor.native_tab_successor = Some((WindowId::new(2, 20_003), frame));
    reactor.handle_event(Event::WindowServerDestroyed(
        old_wsid,
        space,
        SpaceEventKind::User,
    ));
    reactor.discover_test_windows(2, vec![(new, new_info)], vec![new, separate]);
    window_server::set_window_ordered_in_override(old_wsid, None);

    let expected: Vec<_> = before
        .iter()
        .map(|(wid, frame)| (if *wid == old { new } else { *wid }, *frame))
        .collect();
    assert_eq!(test_layout(&mut reactor, space, screen), expected);
}

#[test]
fn native_tab_switches_in_two_groups_preserve_each_groups_slot() {
    let (_apps, mut reactor, screen, space, first, second) = native_tab_layout_fixture();
    // Switch both groups, then return to their original tabs. Neither group
    // may inherit the other's slot, width, or identity.
    for (old, incoming) in [
        (first, WindowId::new(2, 3)),
        (second, WindowId::new(2, 4)),
        (WindowId::new(2, 3), first),
        (WindowId::new(2, 4), second),
    ] {
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, old));
        let mut expected = test_layout(&mut reactor, space, screen);
        let mut info = reactor.state.windows.window(old).unwrap().info.clone();
        let old_wsid = info.sys_id.unwrap();
        info.frame = reactor.state.windows.window(old).unwrap().frame_monotonic;
        info.sys_id = Some(WindowServerId::new(20_000 + incoming.idx.get()));
        info.has_native_tabs = true;
        window_server::set_window_ordered_in_override(old_wsid, Some(false));
        reactor.handle_event(Event::WindowCreated(incoming, info, None, None));
        reactor.handle_event(Event::WindowClosed(old_wsid));
        window_server::set_window_ordered_in_override(old_wsid, None);
        for (wid, _) in &mut expected {
            if *wid == old {
                *wid = incoming;
            }
        }
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, incoming));
        assert_eq!(test_layout(&mut reactor, space, screen), expected);
        assert!(!reactor.state.windows.contains_window(old));
    }
}

#[test]
fn native_tab_floating_transitions_preserve_position_and_floating_state() {
    for departure_first in [false, true] {
        let (mut apps, mut reactor, screen, space, old, separate) = native_tab_layout_fixture();
        reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        apps.simulate_until_quiet(&mut reactor);
        let workspace = reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .active_workspace(space)
            .unwrap();
        let frame = CGRect::new(CGPoint::new(75., 110.), CGSize::new(430., 320.));
        reactor.state.windows.window_mut(old).unwrap().frame_monotonic = frame;
        reactor
            .layout_manager
            .layout_engine
            .store_floating_position(workspace, old, frame);
        let before = test_layout(&mut reactor, space, screen);
        let old_info = reactor.state.windows.window(old).unwrap().info.clone();
        let old_wsid = old_info.sys_id.unwrap();
        let new = WindowId::new(2, 3);
        let new_wsid = WindowServerId::new(20_003);
        let mut info = old_info.clone();
        info.frame = frame;
        info.sys_id = Some(new_wsid);
        info.has_native_tabs = true;
        window_server::set_window_ordered_in_override(old_wsid, Some(false));
        if departure_first {
            reactor.native_tab_successor = Some((WindowId::new(2, 20_003), frame));
            reactor.handle_event(Event::WindowClosed(old_wsid));
            reactor.discover_test_windows(2, vec![(new, info)], vec![new, separate]);
        } else {
            reactor.handle_event(Event::WindowCreated(new, info, None, None));
            reactor.handle_event(Event::WindowClosed(old_wsid));
        }
        window_server::set_window_ordered_in_override(old_wsid, None);
        reactor.handle_event(Event::ApplicationMainWindowChanged(2, Some(new), Quiet::No));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, new));
        assert!(reactor.layout_manager.layout_engine.is_window_floating(new));
        assert_eq!(
            reactor.layout_manager.layout_engine.get_floating_position(workspace, new),
            Some(frame)
        );
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            before,
            "floating tab changes must not rearrange tiled windows"
        );
        let mut restored = old_info;
        restored.frame = frame;
        restored.has_native_tabs = false;
        reactor.native_tab_successor = Some((WindowId::new(2, old_wsid.as_u32()), frame));
        window_server::set_window_ordered_in_override(new_wsid, Some(false));
        reactor.handle_event(Event::WindowClosed(new_wsid));
        reactor.discover_test_windows(2, vec![(old, restored)], vec![old, separate]);
        window_server::set_window_ordered_in_override(new_wsid, None);
        assert!(reactor.layout_manager.layout_engine.is_window_floating(old));
        assert_eq!(
            reactor.layout_manager.layout_engine.get_floating_position(workspace, old),
            Some(frame)
        );
    }
}

#[test]
fn native_tab_matching_does_not_merge_independent_windows() {
    for (tabbed, outgoing_hidden, same_frame) in [
        (false, true, true),
        (true, false, true),
        (true, true, false),
    ] {
        let (_apps, mut reactor, screen, space, old, separate) = native_tab_layout_fixture();
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, separate));
        let before = test_layout(&mut reactor, space, screen);
        let new = WindowId::new(2, 3);
        let mut info = reactor.state.windows.window(old).unwrap().info.clone();
        let wsid = info.sys_id.unwrap();
        info.sys_id = Some(WindowServerId::new(20_003));
        info.frame = reactor.state.windows.window(old).unwrap().frame_monotonic;
        info.has_native_tabs = tabbed;
        if !same_frame {
            info.frame.origin.x += 40.0;
        }
        window_server::set_window_ordered_in_override(wsid, Some(!outgoing_hidden));
        reactor.replace_native_tab(new, &mut info);
        window_server::set_window_ordered_in_override(wsid, None);
        assert_eq!(test_layout(&mut reactor, space, screen), before);
        assert!(reactor.state.windows.contains_window(old));
        assert!(!reactor.state.windows.contains_window(new));
    }
}

#[test]
fn native_tab_departure_preserves_focus_before_notifications_and_discovery() {
    for (ax_first, server_first, discovered, invalidated) in [
        (false, false, true, false),
        (true, false, true, false),
        (true, true, true, false),
        (false, false, false, false),
        (false, false, true, true),
        (false, false, false, true),
    ] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let old_tab = WindowId::new(2, 1);
        let new_tab = WindowId::new(2, 2);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
        apps.make_app_and_settle(&mut reactor, 2, make_windows(if discovered { 2 } else { 1 }));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(old_tab, space));
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;

        // Native focus has moved, but its notifications and AX discovery can lag
        // behind the outgoing tab's Space departure in either order.
        if ax_first {
            reactor.handle_event(Event::ApplicationMainWindowChanged(2, Some(new_tab), Quiet::No));
        }
        if server_first {
            reactor.handle_event(Event::WindowServerFocusChanged(new_tab, space));
        }
        if invalidated {
            reactor.handle_event(Event::WindowInvalidated(
                old_tab,
                super::WindowInvalidationSource::AxDestroyedNotification,
            ));
        }
        let native_new = WindowId::new(2, 20_002);
        reactor.native_focus_for_removal = Some(native_new);
        let wsid = reactor.test_window_server_id(old_tab);
        reactor.handle_event(Event::WindowServerHidden(wsid));
        window_server::set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User));
        window_server::set_window_ordered_in_override(wsid, None);
        reactor.native_focus_for_removal = None;

        let raises: Vec<_> = std::iter::from_fn(|| raise_rx.try_recv().ok()).collect();
        assert!(
            raises.is_empty(),
            "a native tab switch must not request fallback focus: {raises:?}"
        );
        assert!(!reactor.state.windows.contains_window(old_tab));
        if discovered {
            reactor.handle_event(Event::WindowServerFocusChanged(new_tab, space));
            assert_eq!(
                reactor.layout_manager.layout_engine.focused_window(),
                Some(new_tab)
            );
            assert!(reactor.create_window_data(new_tab).unwrap().is_focused);
        } else {
            assert!(
                reactor.window_inventory_manager.in_flight.contains_key(&2),
                "an unknown native successor must request AX discovery"
            );
        }
    }
}

#[test]
fn native_tab_departure_keeps_recovery_without_a_native_successor() {
    for successor_state in ["missing", "unchanged", "other-app", "inactive"] {
        let (mut apps, mut reactor) = test_context_with_workspace_count(2);
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let old_tab = WindowId::new(2, 1);
        let new_tab = WindowId::new(2, 2);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
        apps.make_app_and_settle(&mut reactor, 2, make_windows(2));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(old_tab, space));
        // Even a fresh AX hint must not suppress recovery without native evidence.
        reactor.handle_event(Event::ApplicationMainWindowChanged(2, Some(new_tab), Quiet::No));
        let native = match successor_state {
            "unchanged" => Some(old_tab),
            "other-app" => Some(WindowId::new(1, 10_001)),
            "inactive" => {
                let inactive = reactor.test_workspace(space, 1);
                assert!(reactor.assign_test_window_to_workspace(space, new_tab, inactive));
                Some(WindowId::new(2, 20_002))
            }
            _ => None,
        };
        reactor.native_focus_for_removal = native;
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;
        let wsid = reactor.test_window_server_id(old_tab);
        reactor.handle_event(Event::WindowServerHidden(wsid));
        window_server::set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User));
        window_server::set_window_ordered_in_override(wsid, None);
        reactor.native_focus_for_removal = None;

        let raises: Vec<_> = std::iter::from_fn(|| raise_rx.try_recv().ok())
            .map(|(_, request)| request)
            .collect();
        assert!(
            raises.iter().any(|request| matches!(request,
                raise_manager::Event::RaiseRequest(RaiseRequest { focus_window: Some((wid, _)), .. })
                    if *wid != old_tab
            )),
            "{successor_state} native focus must not suppress recovery: {raises:?}"
        );
    }
}

#[test]
fn closing_focused_window_refocuses_survivor() {
    for mode in [
        LayoutMode::Traditional,
        LayoutMode::Stack,
        LayoutMode::Scrolling,
    ] {
        for ax_first in [false, true] {
            for (closed_idx, survivor_idx) in [(2, 3), (3, 2)] {
                let (mut apps, mut reactor) = test_context_with_workspace_count(2);
                let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
                let space = SpaceId::new(1);
                let survivor = WindowId::new(1, survivor_idx);
                let closed = WindowId::new(1, closed_idx);
                let other_workspace_window = WindowId::new(1, 4);

                apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(4));
                let active_workspace = reactor
                    .layout_manager
                    .layout_engine
                    .workspaces()
                    .active_workspace(space)
                    .unwrap();
                let other_workspace = reactor
                    .test_workspace_ids(space)
                    .into_iter()
                    .find(|workspace| *workspace != active_workspace)
                    .unwrap();
                assert!(reactor.assign_test_window_to_workspace(
                    space,
                    other_workspace_window,
                    other_workspace
                ));
                assert!(reactor.assign_test_window_to_workspace(
                    space,
                    WindowId::new(1, 1),
                    other_workspace
                ));
                reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                    workspace: None,
                    mode,
                });
                apps.simulate_until_quiet(&mut reactor);
                let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
                reactor.communication_manager.raise_manager_tx = raise_manager_tx;
                reactor.handle_event(Event::ApplicationGloballyActivated(1));
                reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, closed));
                assert_eq!(
                    reactor.layout_manager.layout_engine.focused_window(),
                    Some(closed)
                );
                while raise_manager_rx.try_recv().is_ok() {}

                let wsid = reactor.test_window_server_id(closed);
                if ax_first {
                    reactor.handle_event(Event::WindowInvalidated(
                        closed,
                        super::WindowInvalidationSource::AxDestroyedNotification,
                    ));
                    reactor.handle_event(Event::WindowServerHidden(wsid));
                    window_server::set_window_ordered_in_override(wsid, Some(false));
                    reactor.handle_event(Event::WindowServerDestroyed(
                        wsid,
                        space,
                        SpaceEventKind::User,
                    ));
                    window_server::set_window_ordered_in_override(wsid, None);
                } else {
                    reactor.handle_event(Event::WindowClosed(wsid));
                }

                let requests: Vec<_> = std::iter::from_fn(|| raise_manager_rx.try_recv().ok())
                    .map(|(_, event)| event)
                    .collect();
                assert!(
                requests.iter().any(|event| matches!(
                    event,
                    raise_manager::Event::RaiseRequest(RaiseRequest { focus_window: Some((wid, _)), app_handles, .. })
                        if *wid == survivor && app_handles.contains_key(&survivor.pid)
                )),
                "{mode:?}, ax_first={ax_first}: closing the focused window must request deliverable focus for the survivor: {requests:?}"
            );
                reactor.handle_event(Event::WindowServerFocusChanged(survivor, space));
                assert!(reactor.create_window_data(survivor).unwrap().is_focused);
            }
        }
    }
}

#[test]
fn closing_focused_app_refocuses_surviving_app() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let closed = WindowId::new(1, 1);
    let survivor = WindowId::new(2, 1);

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(1));
    apps.make_app_and_settle(&mut reactor, 2, make_windows(1));
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, closed));
    while raise_manager_rx.try_recv().is_ok() {}

    // A stale native snapshot must not suppress recovery after the whole app exits.
    reactor.native_focus_for_removal = Some(WindowId::new(1, 99));
    reactor.handle_event(Event::ApplicationThreadTerminated(1));

    let requests: Vec<_> = std::iter::from_fn(|| raise_manager_rx.try_recv().ok())
        .map(|(_, event)| event)
        .collect();
    assert!(
        requests.iter().any(|event| matches!(
            event,
            raise_manager::Event::RaiseRequest(RaiseRequest { focus_window: Some((wid, _)), .. })
                if *wid == survivor
        )),
        "closing the focused app must request focus for the survivor: {requests:?}"
    );
    assert_ne!(
        reactor.layout_manager.layout_engine.focused_window(),
        Some(closed)
    );
}

#[test]
fn recovery_retires_genuinely_closed_windows_with_or_without_survivors() {
    for survivors in [0, 1] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let survivor = WindowId::new(1, 1);
        let closed = WindowId::new(1, survivors + 1);

        apps.make_app_and_settle_on_screen(
            &mut reactor,
            screen,
            space,
            1,
            make_windows((survivors + 1) as usize),
        );
        let closed_wsid = reactor.test_window_server_id(closed);

        reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        reactor.handle_event(Event::WindowDestroyed(closed));
        assert!(
            has_window_in_layout(&mut reactor, space, screen, closed),
            "the ambiguous AX edge must be preserved while sleep quarantine is active",
        );

        reactor.handle_event(Event::SystemWoke);
        reactor.handle_event(Event::SessionDidBecomeActive);
        let mut recovered =
            forwarded_space_state(make_screen_snapshots(vec![screen], vec![Some(space)]));
        recovered.membership_complete = true;
        if survivors == 1 {
            recovered
                .active_window_spaces
                .insert(reactor.test_window_server_id(survivor), space);
        }

        crate::sys::window_server::set_window_ordered_in_override(closed_wsid, Some(false));
        reactor.handle_event(Event::SpaceStateChanged(recovered));
        reactor.discover_test_windows(
            1,
            vec![],
            if survivors == 1 {
                vec![survivor]
            } else {
                vec![]
            },
        );
        crate::sys::window_server::set_window_ordered_in_override(closed_wsid, None);

        assert!(reactor.state.windows.record(closed).is_none());
        assert!(!has_window_in_layout(&mut reactor, space, screen, closed));
        if survivors == 1 {
            assert!(reactor.state.windows.contains_window(survivor));
            assert!(has_window_in_layout(&mut reactor, space, screen, survivor));
        }
        assert_eq!(
            test_layout(&mut reactor, space, screen).len(),
            survivors as usize,
            "post-sleep discovery must not retain a stale layout slot for the closed window",
        );
    }
}

#[test]
fn authoritative_destruction_removes_window_server_backed_state() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
    let wsid = reactor.test_window_server_id(wid);

    reactor.handle_event(Event::WindowDestroyed(wid));

    assert!(reactor.state.windows.record(wid).is_none());
    assert_eq!(reactor.state.windows.tracked_window_id(wsid), None);
    assert_eq!(reactor.state.windows.workspace_for_window(wid), None);
}

#[test]
fn authoritative_active_space_membership_comes_from_space_window_ids_directly() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wsid_a = WindowServerId::new(41);
    let wsid_b = WindowServerId::new(42);

    crate::sys::window_server::set_space_window_list_for_connection_override(Some(vec![
        wsid_a.as_u32(),
        wsid_b.as_u32(),
    ]));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    let before = crate::sys::window_server::window_order_query_count();
    let snapshot = reactor.authoritative_active_space_windows();
    assert_eq!(crate::sys::window_server::window_order_query_count(), before);

    crate::sys::window_server::set_space_window_list_for_connection_override(None);

    let ids: Vec<_> = snapshot.into_iter().map(|(wsid, _)| wsid).collect();
    assert_eq!(
        ids,
        vec![wsid_a, wsid_b],
        "active-space membership should be built from the space's own WS ids rather than the lagging global visible-window list"
    );
}

#[test]
fn authoritative_active_space_membership_queries_each_active_space_independently() {
    let mut reactor = test_reactor();
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let wsid_left = WindowServerId::new(41);
    let wsid_right = WindowServerId::new(42);

    crate::sys::window_server::set_space_window_list_for_space_override(
        space1.get(),
        Some(vec![wsid_left.as_u32()]),
    );
    crate::sys::window_server::set_space_window_list_for_space_override(
        space2.get(),
        Some(vec![wsid_right.as_u32()]),
    );
    crate::sys::window_server::set_window_spaces_override(wsid_left, Some(vec![space1.get()]));
    crate::sys::window_server::set_window_spaces_override(wsid_right, Some(vec![space2.get()]));

    reactor.handle_event(space_state_event(vec![left, right], vec![
        Some(space1),
        Some(space2),
    ]));
    let mut snapshot = reactor.authoritative_active_space_windows();

    crate::sys::window_server::set_space_window_list_for_space_override(space1.get(), None);
    crate::sys::window_server::set_space_window_list_for_space_override(space2.get(), None);
    crate::sys::window_server::set_window_spaces_override(wsid_left, None);
    crate::sys::window_server::set_window_spaces_override(wsid_right, None);

    snapshot.sort_unstable_by_key(|(wsid, _)| wsid.as_u32());
    assert_eq!(
        snapshot,
        vec![(wsid_left, Some(space1)), (wsid_right, Some(space2))],
        "multi-display active-space membership should be collected per active space so stale union snapshots do not keep windows visible after topology changes"
    );
}

#[test]
fn empty_active_space_membership_during_wake_race_does_not_blank_known_active_windows() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(10001);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

    reactor.mark_test_window_visible_in_space(wsid, space);

    crate::sys::window_server::set_space_window_list_for_connection_override(Some(vec![]));
    reactor.space_state.membership_complete = false;
    let active_windows = reactor.authoritative_active_space_windows();
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(changes, active_windows, true, &[])
    });
    crate::sys::window_server::set_space_window_list_for_connection_override(None);

    assert!(
        reactor.state.windows.is_window_visible(wsid),
        "a transient empty active-space WS-id result after wake must not blank windows we already know belong to the active space"
    );
    assert!(
        has_window_in_layout(&mut reactor, space, screen, wid),
        "preserving the visibility basis must also preserve the active workspace layout until discovery catches up"
    );
    let mut snapshot =
        forwarded_space_state(make_screen_snapshots(vec![screen], vec![Some(space)]));
    snapshot.membership_complete = true;
    snapshot.active_window_spaces.clear();
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    assert!(!reactor.state.windows.is_window_visible(wsid));
    assert!(reactor.test_workspace_for_window(space, wid).is_some());
    assert!(has_window_in_layout(&mut reactor, space, screen, wid));
}

#[test]
fn wsid_rekey_preserves_non_default_workspace_without_app_rules() {
    for created_event in [false, true] {
        let (mut apps, mut reactor) = test_context_with_workspace_count(2);
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let old_wid = WindowId::new(1, 1);
        let new_wid = WindowId::new(1, 99);

        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));

        let workspaces = reactor.test_workspace_ids(space);
        let secondary_workspace = workspaces[1];

        assert!(reactor.assign_test_window_to_workspace(space, old_wid, secondary_workspace));
        assert!(reactor.set_test_active_workspace(space, secondary_workspace));

        let wsid = reactor.test_window_server_id(old_wid);
        if created_event {
            let mut info = make_window(99);
            info.sys_id = Some(wsid);
            reactor.handle_event(Event::WindowCreated(new_wid, info, None, None));
        } else {
            rekey_window(&mut reactor, old_wid, new_wid);
        }
        assert_eq!(reactor.state.windows.tracked_window_count(), 1);
        assert_eq!(reactor.state.windows.tracked_window_id(wsid), Some(new_wid));
        assert!(!reactor.state.windows.contains_window(old_wid));
        reactor.state.windows.debug_assert_invariants();

        assert_eq!(
            reactor.test_workspace_for_window(space, new_wid),
            Some(secondary_workspace),
            "AX id churn for the same WindowServer window must preserve its workspace assignment"
        );
        assert_eq!(
            reactor.state.windows.workspace_for_window(old_wid),
            None,
            "old AX window id should relinquish its assignment after rekey"
        );
    }
}
#[test]
fn wsid_rekey_preserves_floating_membership_and_position() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let old_wid = WindowId::new(1, 1);
    let new_wid = WindowId::new(1, 99);
    let stored_position = CGRect::new(CGPoint::new(320., 180.), CGSize::new(240., 200.));

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(1), Some(old_wid));

    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(old_wid));

    let active_workspace = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .active_workspace(space)
        .expect("active workspace");
    reactor.layout_manager.layout_engine.store_floating_position(
        active_workspace,
        old_wid,
        stored_position,
    );

    rekey_window(&mut reactor, old_wid, new_wid);

    assert!(!reactor.layout_manager.layout_engine.is_window_floating(old_wid));
    assert!(reactor.layout_manager.layout_engine.is_window_floating(new_wid));
    assert_eq!(
        reactor
            .layout_manager
            .layout_engine
            .get_floating_position(active_workspace, old_wid),
        None
    );
    assert_eq!(
        reactor
            .layout_manager
            .layout_engine
            .get_floating_position(active_workspace, new_wid),
        Some(stored_position)
    );
}

#[test]
fn native_space_resolution_queries_only_when_needed() {
    use crate::sys::window_server::{set_window_spaces_override, window_space_query_count};

    // Exercise all live outcomes, including unavailable and a third space.
    for pending_move in [false, true] {
        for live_id in [None, Some(1), Some(2), Some(3)] {
            let (reactor, _wid, wsid, origin, target, _) = if pending_move {
                reactor_with_window_moved_to_space2()
            } else {
                reactor_with_window_on_space1()
            };
            let live = live_id.map(SpaceId::new);
            set_window_spaces_override(wsid, Some(live_id.into_iter().collect()));
            for observation in [Some(origin), Some(target), None] {
                let before = window_space_query_count();
                let resolved = reactor.resolve_native_space(wsid, observation);
                let queries = window_space_query_count() - before;
                let needs_live =
                    observation.is_none() || (pending_move && observation != Some(target));
                let expected = match observation {
                    Some(observed) if pending_move && observed != target => {
                        Some(if live == Some(observed) {
                            observed
                        } else {
                            target
                        })
                    }
                    Some(observed) => Some(observed),
                    None => {
                        live.or(if pending_move { Some(target) } else { None }).or(Some(origin))
                    }
                };
                assert_eq!(
                    resolved, expected,
                    "pending={pending_move}, observation={observation:?}, live={live:?}"
                );
                assert_eq!(
                    queries,
                    usize::from(needs_live),
                    "pending={pending_move}, observation={observation:?}, live={live:?}"
                );
            }
            set_window_spaces_override(wsid, None);
        }
    }
    // Geometry is used only when no native or prior WindowServer state exists.
    {
        let mut reactor = test_reactor();
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        let space2 = SpaceId::new(2);
        reactor.handle_event(space_state_event(vec![left, right], vec![
            Some(SpaceId::new(1)),
            Some(space2),
        ]));
        let frame = CGRect::new(CGPoint::new(1200., 100.), CGSize::new(400., 400.));
        let wsid = WindowServerId::new(9999);
        set_window_spaces_override(wsid, Some(vec![]));
        assert_eq!(reactor.resolve_native_space(wsid, None), None);
        assert_eq!(reactor.best_space_for_window(&frame, Some(wsid)), Some(space2));
        set_window_spaces_override(wsid, None);
    }
}

fn laid_out_frame(
    reactor: &mut Reactor,
    space: SpaceId,
    screen: CGRect,
    wid: WindowId,
) -> Option<CGRect> {
    let gaps = reactor.config.settings.layout.gaps.clone();
    reactor
        .layout_manager
        .layout_engine
        .calculate_layout_with_virtual_workspaces(
            &reactor.state.windows,
            space,
            screen,
            &gaps,
            Default::default(),
            |q| reactor.state.windows.window(q).map(|w| w.frame_monotonic),
            &[screen],
        )
        .into_iter()
        .find(|(w, _)| *w == wid)
        .map(|(_, f)| f)
}

#[test]
fn floating_window_toggles_to_fullscreen() {
    let (mut reactor, wid, space1, screen, _floating_frame) = reactor_with_floating_window();
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    let laid_out = laid_out_frame(&mut reactor, space1, screen, wid).expect("window laid out");
    assert!(
        laid_out.same_as(screen),
        "expected fullscreen {screen:?}, got {laid_out:?}"
    );
}

#[test]
fn floating_window_toggle_off_restore_previous_frame() {
    let (mut reactor, wid, space1, screen, floating_frame) = reactor_with_floating_window();
    // Turn on
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    // Turn off
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    let laid_out = laid_out_frame(&mut reactor, space1, screen, wid).expect("window laid out");
    assert!(
        laid_out.same_as(floating_frame),
        "expected restore to {floating_frame:?}, got {laid_out:?}"
    );
}

#[test]
fn floating_window_toggles_to_fullscreen_within_gaps() {
    let (mut reactor, wid, space1, screen, _floating_frame) = reactor_with_floating_window();
    // Assymetric gaps to prevent swapped left/right or swapped width/height bugs from passing
    reactor.config.settings.layout.gaps.outer = OuterGaps {
        top: 10.,
        left: 20.,
        bottom: 30.,
        right: 40.,
    };
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreenWithinGaps);
    let expected = CGRect::new(
        CGPoint::new(screen.origin.x + 20., screen.origin.y + 10.),
        CGSize::new(screen.size.width - 20. - 40., screen.size.height - 10. - 30.),
    );
    let laid_out = laid_out_frame(&mut reactor, space1, screen, wid).expect("window laid out");
    assert!(
        laid_out.same_as(expected),
        "expected {expected:?}, got {laid_out:?}"
    );
}

fn menu_fullscreen_flags(
    reactor: &mut Reactor,
    rx: &mut crate::actor::Receiver<menu_bar::Event>,
) -> Vec<bool> {
    reactor.maybe_send_menu_update();
    let mut latest = None;
    while let Ok((_, event)) = rx.try_recv() {
        if let menu_bar::Event::Update(update) = event {
            latest = Some(update);
        }
    }
    let update = latest.expect("expected menu update");
    update.displays[0].workspaces.iter().map(|ws| ws.has_fullscreen).collect()
}

#[test]
fn menu_bar_reports_tiled_fullscreen_per_workspace() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let (tx, mut rx) = crate::actor::channel();
    reactor.menu_manager.menu_tx = Some(tx);

    assert!(!menu_fullscreen_flags(&mut reactor, &mut rx)[0]);

    for command in [
        LayoutCommand::ToggleFullscreen,
        LayoutCommand::ToggleFullscreenWithinGaps,
    ] {
        reactor.handle_test_layout_command(command.clone());
        assert!(menu_fullscreen_flags(&mut reactor, &mut rx)[0], "{command:?}");

        // Inactive workspaces keep reporting their fullscreen window.
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(1));
        let flags = menu_fullscreen_flags(&mut reactor, &mut rx);
        assert!(flags[0] && !flags[1], "{command:?}: {flags:?}");
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(0));

        reactor.handle_test_layout_command(command.clone());
        assert!(!menu_fullscreen_flags(&mut reactor, &mut rx)[0], "{command:?}");
    }
}

#[test]
fn menu_bar_ignores_fullscreen_toggle_on_empty_workspace() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let (tx, mut rx) = crate::actor::channel();
    reactor.menu_manager.menu_tx = Some(tx);

    reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    let flags = menu_fullscreen_flags(&mut reactor, &mut rx);
    assert!(!flags[0] && !flags[1], "{flags:?}");
}

#[test]
fn menu_bar_reports_floating_fullscreen() {
    let (mut reactor, _wid, _space, _screen, _frame) = reactor_with_floating_window();
    let (tx, mut rx) = crate::actor::channel();
    reactor.menu_manager.menu_tx = Some(tx);

    assert!(!menu_fullscreen_flags(&mut reactor, &mut rx)[0]);
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    assert!(menu_fullscreen_flags(&mut reactor, &mut rx)[0]);
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    assert!(!menu_fullscreen_flags(&mut reactor, &mut rx)[0]);
}

#[test]
fn binding_mode_changes_update_query_state_before_broadcast() {
    let mut reactor = test_reactor();
    let (tx, mut rx) = crate::actor::channel();
    reactor.communication_manager.event_broadcaster = tx;
    let (menu_tx, mut menu_rx) = crate::actor::channel();
    reactor.menu_manager.menu_tx = Some(menu_tx);
    assert_eq!(reactor.binding_mode, "default");
    reactor.handle_loop_event(Event::BindingModeChanged { mode: "resize".into() });
    assert_eq!(reactor.binding_mode, "resize");
    assert_eq!(rx.try_recv().unwrap().1, BroadcastEvent::BindingModeChanged {
        previous_mode: "default".into(),
        mode: "resize".into(),
    });
    assert!(matches!(
        menu_rx.try_recv().unwrap().1,
        menu_bar::Event::BindingModeChanged(mode) if mode == "resize"
    ));
    reactor.handle_loop_event(Event::BindingModeChanged { mode: "resize".into() });
    assert!(rx.try_recv().is_err());
    assert!(menu_rx.try_recv().is_err());
    reactor.handle_loop_event(Event::BindingModeChanged { mode: "default".into() });
    assert!(matches!(
        menu_rx.try_recv().unwrap().1,
        menu_bar::Event::BindingModeChanged(mode) if mode == "default"
    ));
}

#[test]
fn overview_drop_rejects_missing_window_workspace_and_display_before_mutation() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 800.))],
        vec![Some(space)],
    ));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(2));
    let window = WindowId::new(1, 1);
    let workspaces = reactor.query_workspaces(Some(space));
    let source = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .workspace_for_window(&reactor.state.windows, space, window)
        .unwrap();
    let destination = workspaces.iter().find(|ws| ws.workspace_id != source).unwrap();
    let intent = OverviewDrop {
        window,
        workspace: destination.workspace_id,
        target: None,
        frame: None,
    };
    for (index, mut invalid) in
        [intent.clone(), intent.clone(), intent.clone()].into_iter().enumerate()
    {
        match index {
            0 => invalid.window = WindowId::new(1, 99),
            1 => invalid.workspace = crate::model::VirtualWorkspaceId::default(),
            _ => {
                invalid.target = Some((
                    WindowId::new(1, 99),
                    crate::layout_engine::WindowDropAction::Stack,
                ))
            }
        }
        let (reply, rx) = std::sync::mpsc::sync_channel(1);
        let before = reactor.layout_calculations.len();
        reactor.handle_event(Event::OverviewDrop { intent: invalid, reply });
        assert!(!rx.recv().unwrap());
        assert_eq!(reactor.layout_calculations.len(), before);
        assert_eq!(
            reactor.layout_manager.layout_engine.workspaces().workspace_for_window(
                &reactor.state.windows,
                space,
                window
            ),
            Some(source)
        );
    }
    let screens = std::mem::take(&mut reactor.space_state.screens);
    let removed = intent.clone();
    let (reply, rx) = std::sync::mpsc::sync_channel(1);
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::OverviewDrop { intent: removed, reply });
    assert!(!rx.recv().unwrap());
    assert_eq!(reactor.layout_calculations.len(), before);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().workspace_for_window(
            &reactor.state.windows,
            space,
            window
        ),
        Some(source)
    );
    let (reply, rx) = std::sync::mpsc::sync_channel(1);
    reactor.space_state.screens = screens;
    reactor.handle_event(Event::OverviewDrop { intent, reply });
    assert!(rx.recv().unwrap());
    assert_ne!(
        reactor.layout_manager.layout_engine.workspaces().workspace_for_window(
            &reactor.state.windows,
            space,
            window
        ),
        Some(source)
    );
}

#[test]
fn overview_cross_display_drop_arranges_only_source_and_destination_spaces() {
    let (mut apps, mut reactor) = test_context();
    let source = SpaceId::new(1);
    let destination = SpaceId::new(2);
    reactor.handle_event(space_state_event(
        vec![
            CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 800.)),
            CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1200., 900.)),
            CGRect::new(CGPoint::new(2200., 0.), CGSize::new(1000., 800.)),
        ],
        vec![Some(source), Some(destination), Some(SpaceId::new(3))],
    ));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(2));
    let window = WindowId::new(1, 1);
    let target = reactor.query_workspaces(Some(destination))[1].workspace_id;
    let intent = OverviewDrop {
        window,
        workspace: target.clone(),
        target: None,
        frame: None,
    };
    let (reply, rx) = std::sync::mpsc::sync_channel(1);
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::OverviewDrop { intent, reply });
    assert!(rx.recv().unwrap());
    assert_eq!(&reactor.layout_calculations[before..], &[source, destination]);
    assert!(
        reactor
            .transaction_manager
            .get_target_frame(reactor.test_window_server_id(window))
            .is_some_and(|frame| frame.origin.x >= 1000.0)
    );
    assert_eq!(
        reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .workspace_for_window(&reactor.state.windows, destination, window)
            .unwrap(),
        target
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().workspace_for_window(
            &reactor.state.windows,
            source,
            window
        ),
        None
    );
    apps.simulate_until_quiet(&mut reactor);
    for (wid, space) in [(window, destination), (WindowId::new(1, 2), source)] {
        let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
        let expected = laid_out_frame(&mut reactor, space, screen, wid).unwrap();
        assert!(apps.windows[&wid].frame.same_as(expected));
    }
}

#[test]
fn overview_selects_exact_display_workspace_without_back_and_forth() {
    let mut settings = crate::common::config::VirtualWorkspaceSettings::default();
    settings.workspace_auto_back_and_forth = true;
    let mut reactor = test_reactor_with_workspace_settings(&settings);
    let left_space = SpaceId::new(1);
    let right_space = SpaceId::new(2);
    reactor.handle_event(space_state_event(
        vec![
            CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.)),
            CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.)),
        ],
        vec![Some(left_space), Some(right_space)],
    ));
    let right = reactor.query_workspaces(Some(right_space));
    let left_active =
        reactor.layout_manager.layout_engine.workspaces().active_workspace(left_space);
    let target = right[1].workspace_id;
    reactor.handle_event(Event::OverviewSelectWorkspace {
        display: "test-display-1".into(),
        workspace: target.clone(),
        window: None,
        transition: None,
    });
    let selected = reactor.layout_manager.layout_engine.workspaces().active_workspace(right_space);
    assert_ne!(selected, Some(right[0].workspace_id));
    assert_eq!(selected, Some(target));
    let before = reactor.layout_calculations.len();
    reactor.handle_event(Event::OverviewSelectWorkspace {
        display: "test-display-1".into(),
        workspace: target,
        window: None,
        transition: None,
    });
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(right_space),
        selected
    );
    assert_eq!(reactor.layout_calculations.len(), before);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(left_space),
        left_active
    );
    reactor.handle_event(Event::OverviewSelectWorkspace {
        display: "test-display-1".into(),
        workspace: crate::model::VirtualWorkspaceId::default(),
        window: None,
        transition: None,
    });
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(right_space),
        selected
    );
}

#[test]
fn mission_control_keeps_display_remaps_when_a_newer_membership_sample_arrives() {
    for transition in 0..3 {
        let (mut reactor, wid, wsid, origin, _, frame) = reactor_with_window_on_space1();
        let workspace = reactor.test_workspace_for_window(origin, wid).unwrap();
        let target = SpaceId::new(39);
        reactor.handle_event(Event::MissionControlNativeEntered);
        let mut remapped =
            forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
        remapped.space_remaps.push((origin, target));
        remapped.should_force_refresh_layout = true;
        remapped.active_window_spaces.insert(wsid, target);
        reactor.handle_event(Event::SpaceStateChanged(remapped.clone()));
        if transition == 2 {
            reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
            reactor.handle_event(Event::MissionControlNativeExited);
            assert!(reactor.refreshes_blocked());
        }
        let mut latest =
            forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
        if transition == 0 {
            latest.revision = remapped.revision;
        }
        latest.active_window_spaces.insert(wsid, target);
        if transition == 2 {
            assert_eq!(
                reactor
                    .pending_space_change_manager
                    .pending_space_change
                    .as_ref()
                    .map(|pending| pending.space_remaps.clone()),
                Some(vec![(origin, target)]),
                "a sample superseded by an invalidation must keep its remap for the next one"
            );
        }
        reactor.handle_event(Event::SpaceStateChanged(latest.clone()));
        // A redelivered older sample must neither replace the newer one nor duplicate remaps.
        reactor.handle_event(Event::SpaceStateChanged(remapped));
        let held = reactor
            .pending_space_change_manager
            .pending_space_change
            .as_ref()
            .map(|pending| (pending.revision, pending.space_remaps.clone()));
        if transition == 2 {
            assert_eq!(
                held, None,
                "the newer sample commits once Mission Control has exited"
            );
            assert_eq!(reactor.space_state.revision, latest.revision);
        } else {
            assert_eq!(held, Some((latest.revision, vec![(origin, target)])));
        }
        crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![target.get()]));
        reactor.handle_event(Event::MissionControlNativeExited);
        crate::sys::window_server::set_window_spaces_override(wsid, None);
        assert_eq!(reactor.test_workspace_for_window(target, wid), Some(workspace));
        assert_eq!(reactor.workspace_command_space(), Some(target));
        reactor.pending_space_change_manager.pending_space_change = Some(latest);
        reactor.space_state.revision += 1;
        reactor.commit_test(|reactor, changes| reactor.try_apply_pending_space_change(changes));
        assert!(reactor.pending_space_change_manager.pending_space_change.is_none());
    }
}

#[test]
fn sample_superseded_before_it_is_handled_keeps_its_remap_for_the_next_sample() {
    let (mut reactor, wid, wsid, origin, _, frame) = reactor_with_window_on_space1();
    let workspace = reactor.test_workspace_for_window(origin, wid).unwrap();
    let target = SpaceId::new(39);
    // The producer already advanced its Space history when it sampled the replug, then
    // invalidated again before the reactor dequeued the sample. Later samples cannot
    // repeat the remap.
    let mut remapped =
        forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
    remapped.space_remaps.push((origin, target));
    remapped.should_force_refresh_layout = true;
    remapped.active_window_spaces.insert(wsid, target);
    reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
    reactor.handle_event(Event::SpaceStateChanged(remapped));
    assert!(reactor.refreshes_blocked());
    assert_eq!(
        reactor.test_workspace_for_window(origin, wid),
        Some(workspace),
        "a superseded sample must not be committed"
    );

    let mut latest = forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
    latest.active_window_spaces.insert(wsid, target);
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![target.get()]));
    reactor.handle_event(Event::SpaceStateChanged(latest));
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    assert!(!reactor.refreshes_blocked());
    assert!(reactor.pending_space_change_manager.pending_space_change.is_none());
    assert_eq!(reactor.test_workspace_for_window(target, wid), Some(workspace));
    assert_eq!(reactor.workspace_command_space(), Some(target));
}

#[test]
fn inconclusive_membership_never_becomes_authoritative_by_retry_exhaustion() {
    use crate::actor::spaces::REFRESH_MAX_RETRIES;
    let (mut reactor, wid, wsid, origin, _, frame) = reactor_with_window_on_space1();
    let workspace = reactor.test_workspace_for_window(origin, wid).unwrap();
    let target = SpaceId::new(39);
    for _ in 0..REFRESH_MAX_RETRIES * 2 {
        let mut sample =
            forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
        sample.display_set_changed = true;
        sample.should_force_refresh_layout = true;
        reactor.handle_event(Event::SpaceStateChanged(sample));
        assert!(reactor.refreshes_blocked());
        assert_eq!(reactor.test_workspace_for_window(origin, wid), Some(workspace));
    }
    let mut complete =
        forwarded_space_state(make_screen_snapshots(vec![frame], vec![Some(target)]));
    complete.membership_complete = true;
    complete.active_window_spaces.insert(wsid, target);
    reactor.handle_event(Event::SpaceStateChanged(complete));
    assert!(!reactor.refreshes_blocked());
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(target));
}

#[test]
fn duplicate_minimize_suspends_geometry_and_preserves_inactive_assignment() {
    for tiled in [false, true] {
        let (mut reactor, wid, _wsid, space, inactive, screen) = reactor_with_window_on_space1();
        if tiled {
            reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        } else {
            let workspace = reactor.test_workspace(inactive, 0);
            assert!(reactor.assign_test_window_to_workspace(inactive, wid, workspace));
        }
        reactor.state.windows.window_mut(wid).unwrap().info.is_minimized = true;

        assert_eq!(has_window_in_layout(&mut reactor, space, screen, wid), tiled);

        let before = reactor.layout_calculations.len();
        reactor.handle_event(Event::WindowMinimized(wid));
        assert_eq!(reactor.layout_calculations.len() - before, usize::from(tiled));
        reactor.handle_event(Event::WindowMinimized(wid));
        assert_eq!(reactor.layout_calculations.len() - before, usize::from(tiled));

        assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
        assert!(reactor.state.windows.workspace_for_window(wid).is_some());
        reactor.state.windows.debug_assert_invariants();
    }
}
#[test]
fn authoritative_snapshot_repairs_hidden_window_stale_in_active_layout() {
    let (mut reactor, moved, moved_wsid, active_space, inactive_space, frame) =
        reactor_with_window_on_space1();
    let retained = WindowId::new(moved.pid, 2);
    let retained_wsid = WindowServerId::new(102);
    let active_workspace = reactor.test_workspace(active_space, 0);
    reactor.assign_test_window_to_active_workspace(active_space, moved);
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(active_space, moved));
    reactor.add_test_window(retained, retained_wsid, Some(active_space), frame);
    assert!(reactor.assign_test_window_to_workspace(active_space, retained, active_workspace,));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(active_space, retained));

    reactor.state.windows.mark_window_visible(WindowServerId::new(99999));
    let queries = crate::sys::window_server::window_space_query_count();
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![
                (moved_wsid, Some(active_space)),
                (retained_wsid, Some(active_space)),
            ],
            false,
            &[],
        )
    });
    assert_eq!(crate::sys::window_server::window_space_query_count(), queries);
    reactor.state.windows.mark_window_hidden(moved_wsid);
    reactor.mark_test_window_visible_in_space(retained_wsid, active_space);
    crate::sys::window_server::set_window_spaces_override(
        moved_wsid,
        Some(vec![inactive_space.get()]),
    );

    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_authoritative_active_window_snapshot(
            changes,
            vec![(retained_wsid, Some(active_space))],
            false,
            &[],
        )
    });

    assert_eq!(
        crate::sys::window_server::window_space_query_count(),
        queries + 1
    );
    crate::sys::window_server::set_window_spaces_override(moved_wsid, None);

    assert_eq!(reactor.assigned_space_for_window_id(moved), Some(inactive_space));
    assert!(reactor.test_workspace_for_window(active_space, moved).is_none());
    assert!(reactor.test_workspace_for_window(inactive_space, moved).is_some());
    assert!(!has_window_in_layout(&mut reactor, active_space, frame, moved));
    assert!(has_window_in_layout(&mut reactor, active_space, frame, retained));
}

#[test]
fn close_and_native_hide_inventory_retile_survivors_without_duplicate_arrange() {
    for native_hide in [false, true] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let closed = WindowId::new(1, 2);
        let survivors = [WindowId::new(1, 1), WindowId::new(1, 3)];

        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
        let closed_wsid = reactor.test_window_server_id(closed);
        let before = apps.windows[&survivors[0]].frame;

        if native_hide {
            // Some apps order a closed window out without emitting WindowClosed or an AX
            // destruction notification. An inventory following the native hide is then
            // the only opportunity to retire its stale layout slot.
            let queries = crate::sys::window_server::window_space_query_count();
            let arrangements = reactor.layout_calculations.len();
            for event in [
                Event::WindowServerHidden(closed_wsid),
                Event::WindowServerHidden(closed_wsid),
                Event::WindowServerUnhidden(closed_wsid),
            ] {
                reactor.handle_event(event);
            }
            assert_eq!(
                apps.requests()
                    .iter()
                    .filter(|request| matches!(request, Request::RefreshWindowInventory(_)))
                    .count(),
                1
            );
            assert_eq!(crate::sys::window_server::window_space_query_count(), queries);
            assert_eq!(reactor.layout_calculations.len(), arrangements);
            assert!(reactor.state.windows.contains_window(closed));
            crate::sys::window_server::set_window_ordered_in_override(closed_wsid, Some(false));
            reactor.discover_test_windows(1, vec![], survivors.to_vec());
            crate::sys::window_server::set_window_ordered_in_override(closed_wsid, None);
        } else {
            let arrangements = reactor.layout_calculations.len();
            reactor.handle_event(Event::WindowClosed(closed_wsid));
            assert_eq!(reactor.layout_calculations.len() - arrangements, 1);
            reactor.handle_event(Event::WindowClosed(closed_wsid));
            assert_eq!(reactor.layout_calculations.len() - arrangements, 1);
        }
        assert!(reactor.state.windows.record(closed).is_none());
        apps.simulate_until_quiet(&mut reactor);

        let layout = test_layout(&mut reactor, space, screen);
        assert_eq!(layout.len(), 2);
        for wid in survivors {
            let expected = layout.iter().find(|(candidate, _)| *candidate == wid).unwrap().1;
            assert!(
                apps.windows[&wid].frame.same_as(expected),
                "surviving window {wid:?} kept a stale frame after close"
            );
        }
        assert!(!before.same_as(apps.windows[&survivors[0]].frame));
        let before = reactor.layout_calculations.len();
        reactor.handle_event(Event::ApplicationThreadTerminated(1));
        assert!(reactor.test_active_workspace_windows(space).is_empty());
        reactor.handle_event(Event::ApplicationThreadTerminated(1));
        assert_eq!(reactor.layout_calculations.len(), before);
        reactor.state.windows.debug_assert_invariants();
    }
}

#[test]
fn inventory_negatives_require_native_authority_even_when_hidden() {
    use crate::model::window_store::InventoryWindowObservation;
    for (invalidated, inactive) in [(false, false), (true, false), (true, true)] {
        for visible in [true, false] {
            for (suitable, ordered_in, retired) in [
                // Ordered out and still an app window is hidden, however its
                // AX element went: AppKit's `orderOut:` posts
                // `AXUIElementDestroyed` (WL-08). Retargeted from upstream's
                // `invalidated && !inactive`.
                (Some(true), Some(false), false),
                (Some(true), Some(true), false),
                (Some(true), None, false),
                (None, Some(true), false),
                (None, None, false),
                (Some(false), None, !inactive),
                (None, Some(false), !inactive),
            ] {
                let (mut reactor, wid, wsid, _, _, _) = reactor_with_window_on_space1();
                if invalidated {
                    reactor.handle_event(Event::WindowInvalidated(
                        wid,
                        super::WindowInvalidationSource::StaleAxElement,
                    ));
                }
                reactor.state.windows.observe_native_visibility(wsid, visible);
                let result = reactor.state.windows.inventory_retirements(
                    wid.pid,
                    [],
                    |_| inactive,
                    |_, _| InventoryWindowObservation {
                        info: None,
                        suitable,
                        ordered_in,
                    },
                );
                assert_eq!(result, if retired { vec![wid] } else { vec![] });
                assert!(reactor.state.windows.contains_window(wid));
            }
        }
    }
}

#[test]
fn inventory_observes_only_eligible_omitted_windows() {
    use crate::model::window_store::InventoryWindowObservation;
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(5));
    let windows: Vec<_> = (1..=5).map(|index| WindowId::new(1, index)).collect();
    reactor.state.windows.window_mut(windows[2]).unwrap().info.is_minimized = true;
    reactor.state.windows.suspend_window_to_native_fullscreen(
        windows[4],
        None,
        Some(space),
        SpaceId::new(99),
        NativeFullscreenTransition::Suspended,
    );
    let omitted_wsid = reactor.test_window_server_id(windows[1]);
    let mut observed = Vec::new();
    let retired = reactor.state.windows.inventory_retirements(
        1,
        [windows[0]],
        |wid| wid == windows[3],
        |wsid, _| {
            observed.push(wsid);
            InventoryWindowObservation {
                info: None,
                suitable: None,
                ordered_in: Some(false),
            }
        },
    );
    assert_eq!(observed, vec![omitted_wsid]);
    assert_eq!(retired, vec![windows[1]]);
    reactor.state.windows.debug_assert_invariants();
}

/// Upstream's own recovery of a departed display's windows -- the workspace
/// ordinal a window goes back to, the tree it left -- runs only with the
/// display record off (decision 18 of the v0.8.6 merge, DC-04). The tests
/// that pin it as upstream wrote them turn the record off first; with it on,
/// the record's return is what puts windows back, and its tests are
/// `display_archive::*`.
fn with_the_record_off(reactor: &mut Reactor) {
    reactor.config.settings.restore_display_layouts = false;
}

#[test]
fn topology_snapshot_preserves_workspace_placement_with_incomplete_delta() {
    // Reused ID, removed display, and stable ownership during unrelated churn.
    for (scenario, early_move) in (0..5).flat_map(|scenario| [(scenario, false), (scenario, true)])
    {
        let (mut apps, mut reactor) = test_context_with_workspace_count(4);
        with_the_record_off(&mut reactor);
        let old = SpaceId::new(1);
        let destination = SpaceId::new(327);
        let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let mut before =
            make_screen_snapshots(vec![frame, frame], vec![Some(old), Some(destination)]);
        before[0].display_uuid = "external".into();
        before[1].display_uuid = "builtin".into();
        before[1].frame.origin.x = 1000.;
        if scenario == 0 {
            before.pop();
        }
        reactor.handle_event(space_state_event_from_screens(before.clone()));
        reactor.config.virtual_workspaces.app_rules =
            vec![crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp44".into()),
                workspace: Some(WorkspaceSelector::Index(0)),
                ..Default::default()
            }];
        apps.make_app_and_settle(&mut reactor, 44, make_windows(2));
        let windows = [WindowId::new(44, 1), WindowId::new(44, 2)];
        for (index, wid) in windows.into_iter().enumerate() {
            let workspace = reactor.test_workspace(old, index + 1);
            assert!(reactor.assign_test_window_to_workspace(old, wid, workspace));
        }
        let original_old_workspace = reactor.test_workspace(old, 3);
        let active = reactor.test_workspace(destination, 3);
        assert!(reactor.set_test_active_workspace(destination, active));
        let after = match scenario {
            0 => {
                let mut screens = before.clone();
                screens[0].space = Some(destination);
                let mut builtin = screens[0].clone();
                builtin.display_uuid = "builtin".into();
                builtin.id = crate::sys::screen::ScreenId::new(2);
                builtin.space = Some(old);
                screens.push(builtin);
                screens
            }
            1 => vec![before[1].clone()],
            4 => {
                let mut screens = before;
                screens[0].space = Some(SpaceId::new(5));
                screens[1].frame.origin.x += 50.;
                screens
            }
            _ => before,
        };
        let mut snapshot = forwarded_space_state(after);
        snapshot.display_set_changed = scenario != 3;
        snapshot.should_force_refresh_layout = scenario != 3;
        snapshot.membership_complete = true;
        if scenario == 4 {
            snapshot.display_space_ids.insert("external".into(), vec![old, SpaceId::new(5)]);
        }
        snapshot.space_remaps.clear();
        snapshot.active_window_spaces.clear();
        for wid in windows {
            crate::sys::window_server::set_window_spaces_override(
                reactor.test_window_server_id(wid),
                Some(vec![destination.get()]),
            );
            snapshot
                .active_window_spaces
                .insert(reactor.test_window_server_id(wid), destination);
        }
        if early_move {
            for wid in windows {
                reactor.handle_event(Event::WindowServerAppeared(
                    reactor.test_window_server_id(wid),
                    destination,
                    SpaceEventKind::User,
                ));
                assert_eq!(reactor.assigned_space_for_window_id(wid), Some(old));
            }
            for wid in windows {
                for x in [1100., 1200.] {
                    reactor.handle_event(Event::WindowFrameChanged(
                        wid,
                        CGRect::new(CGPoint::new(x, 100.), CGSize::new(800., 600.)),
                        None,
                        Requested(false),
                        Some(MouseState::Up),
                    ));
                }
            }
            reactor.discover_test_windows(44, vec![], windows.to_vec());
            for wid in windows {
                assert_eq!(reactor.assigned_space_for_window_id(wid), Some(old));
            }
            if scenario == 1 {
                let manual = reactor.test_workspace(destination, 0);
                assert!(reactor.assign_test_window_to_workspace(destination, windows[1], manual));
            }
            reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
            snapshot.revision = next_test_topology_revision();
        }
        if early_move && scenario == 0 {
            let mut incomplete = snapshot.clone();
            incomplete.membership_complete = false;
            incomplete.active_window_spaces.clear();
            reactor.handle_event(Event::SpaceStateChanged(incomplete));
            assert!(
                reactor.refreshes_blocked(),
                "deferred geometry cannot authorize writes"
            );
            apps.simulate_until_quiet(&mut reactor);
            for wid in windows {
                assert_eq!(reactor.assigned_space_for_window_id(wid), Some(old));
            }
            snapshot.revision = next_test_topology_revision();
            snapshot.display_set_changed = false;
            snapshot.should_force_refresh_layout = false;
        }
        reactor.handle_event(Event::SpaceStateChanged(snapshot));
        for (index, wid) in windows.into_iter().enumerate() {
            crate::sys::window_server::set_window_spaces_override(
                reactor.test_window_server_id(wid),
                None,
            );
            assert_eq!(reactor.assigned_space_for_window_id(wid), Some(destination));
            let ordinal = if early_move && scenario == 1 && index == 1 {
                0 // A manual placement after the early native event wins.
            } else if scenario >= 2 {
                3
            } else {
                index + 1
            };
            let expected = reactor.test_workspace(destination, ordinal);
            assert_eq!(
                reactor.test_workspace_for_window(destination, wid),
                Some(expected),
                "scenario {scenario}, early move {early_move}"
            );
        }
        if scenario == 0 {
            assert_eq!(reactor.test_workspace(old, 3), original_old_workspace);
        }
        if scenario == 3 && early_move {
            let mut later = forwarded_space_state(vec![reactor.space_state.screens[1].clone()]);
            later.display_set_changed = true;
            later.should_force_refresh_layout = true;
            later.membership_complete = true;
            for wid in windows {
                later
                    .active_window_spaces
                    .insert(reactor.test_window_server_id(wid), destination);
            }
            reactor.handle_event(Event::SpaceStateChanged(later));
            for wid in windows {
                assert_eq!(reactor.test_workspace_for_window(destination, wid), Some(active));
            }
        }
    }
}

#[test]
fn stack_tabs_follow_focus_without_arranging_windows() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.config.settings.ui.stack_line.enabled = true;
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_events(apps.make_app(1, make_windows(2)));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
    apps.simulate_until_quiet(&mut reactor);
    let (tx, mut rx) = actor::channel();
    reactor.communication_manager.stack_line_tx = Some(tx);
    let first = WindowId::new(1, 1);
    let second = WindowId::new(1, 2);
    for window in [second, first, first] {
        reactor.handle_event(Event::WindowServerFocusChanged(window, space));
        let (_, stack_line::Event::GroupsUpdated { groups, .. }) =
            rx.try_recv().expect("focus-only changes must publish fresh tab selection")
        else {
            panic!("expected tab groups");
        };
        assert!(groups.iter().any(|group| {
            group.tabs.get(group.selected_index).is_some_and(|tab| tab.window_id == window)
        }));
        assert!(
            !apps
                .requests()
                .iter()
                .any(|request| matches!(request, Request::SetWindowFrames(..))),
            "focus must not arrange windows"
        );
    }
}

type Inbox<T> = actor::Receiver<T>;

/// Three offset windows in a stack, with tab and broadcast events captured from the start.
fn stacked_reactor(
    horizontal: bool,
) -> (Apps, Reactor, Inbox<stack_line::Event>, Inbox<BroadcastEvent>) {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.config.settings.layout.stack.stack_offset = 40.0;
    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    reactor.handle_events(apps.make_app(1, make_windows(3)));
    apps.simulate_until_quiet(&mut reactor);
    let (tabs_tx, tabs) = actor::channel();
    let (events_tx, events) = actor::channel();
    reactor.communication_manager.stack_line_tx = Some(tabs_tx);
    reactor.communication_manager.event_broadcaster = events_tx;
    reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
    if horizontal {
        reactor.handle_test_layout_command(LayoutCommand::ToggleOrientation);
    }
    apps.simulate_until_quiet(&mut reactor);
    (apps, reactor, tabs, events)
}

fn last_groups(rx: &mut Inbox<stack_line::Event>) -> Option<Vec<stack_line::GroupInfo>> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter_map(|(_, event)| match event {
            stack_line::Event::GroupsUpdated { groups, .. } => Some(groups),
            _ => None,
        })
        .last()
}

#[test]
fn stack_tabs_publish_in_on_screen_order_and_follow_focus() {
    for horizontal in [true, false] {
        let (mut apps, mut reactor, mut tabs, mut events) = stacked_reactor(horizontal);
        let along = |reactor: &Reactor, window: WindowId| {
            let origin = reactor.state.windows.window(window).unwrap().frame_monotonic.origin;
            if horizontal { origin.x } else { origin.y }
        };
        for idx in [3, 1, 2] {
            let focused = WindowId::new(1, idx);
            reactor.handle_event(Event::WindowServerFocusChanged(focused, SpaceId::new(1)));
            let [group] = &last_groups(&mut tabs).unwrap()[..] else {
                panic!()
            };
            assert_eq!(group.horizontal, horizontal);
            let at: Vec<_> = group.tabs.iter().map(|t| along(&reactor, t.window_id)).collect();
            assert!(at.len() == 3 && at.windows(2).all(|p| p[0] < p[1]), "{at:?}");
            assert_eq!(group.tabs[group.selected_index].window_id, focused);
        }
        // A tab click focuses its window.
        let clicked = WindowId::new(1, 3);
        reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::FocusWindow {
            window_id: clicked.into(),
            window_server_id: None,
        })));
        apps.simulate_until_quiet(&mut reactor);
        let [group] = &last_groups(&mut tabs).unwrap()[..] else {
            panic!()
        };
        assert_eq!(group.tabs[group.selected_index].window_id, clicked);
        // Clients have always received vertical stacks bottom to top.
        let stack = std::iter::from_fn(|| events.try_recv().ok())
            .filter_map(|(_, event)| match event {
                BroadcastEvent::StacksChanged { mut stacks, .. } => stacks.pop(),
                _ => None,
            })
            .last()
            .unwrap();
        let mut expected: Vec<_> =
            group.tabs.iter().map(|t| t.window_id.to_debug_string()).collect();
        if !horizontal {
            expected.reverse();
        }
        assert_eq!(stack.windows, expected);
    }
}

#[test]
fn toggling_stack_tabs_reserves_and_publishes_only_while_enabled() {
    let (mut apps, mut reactor, mut tabs, mut events) = stacked_reactor(false);
    let left = |reactor: &Reactor| {
        reactor
            .state
            .windows
            .window(WindowId::new(1, 1))
            .unwrap()
            .frame_monotonic
            .origin
            .x
    };
    let enabled_left = left(&reactor);
    last_groups(&mut tabs);
    for enabled in [false, true] {
        while events.try_recv().is_ok() {}
        let mut config = reactor.config.clone();
        config.settings.ui.stack_line.enabled = enabled;
        reactor.handle_event(Event::ConfigUpdated(config));
        reactor.handle_event(Event::WindowServerFocusChanged(
            WindowId::new(1, 2),
            SpaceId::new(1),
        ));
        apps.simulate_until_quiet(&mut reactor);
        // A vertical stack's bar sits on its left edge.
        assert_eq!(enabled_left - left(&reactor), if enabled { 0.0 } else { 28.0 });
        assert_eq!(last_groups(&mut tabs).map(|g| g.len()), enabled.then_some(1));
        assert!(
            std::iter::from_fn(|| events.try_recv().ok()).any(|(_, event)| matches!(
                event,
                BroadcastEvent::StacksChanged { stacks, .. }
                    if stacks.len() == 1 && stacks[0].total_count == 3
            )),
            "IPC clients must receive stack data with the overlay enabled={enabled}"
        );
    }
    reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(
        last_groups(&mut tabs),
        Some(Vec::new()),
        "unstacked spaces drop their bars"
    );
}

#[test]
fn stack_tabs_keep_fullscreen_suppression_when_another_display_has_focus() {
    let (mut apps, mut reactor, mut tabs, _) = stacked_reactor(false);
    let first = SpaceId::new(1);
    let second = SpaceId::new(2);
    reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
    apps.simulate_until_quiet(&mut reactor);
    let left = CGRect::new(CGPoint::ZERO, CGSize::new(1000.0, 1000.0));
    let right = CGRect::new(CGPoint::new(1000.0, 0.0), left.size);
    reactor.handle_event(space_state_event_with(
        vec![left, right],
        vec![Some(first), Some(second)],
        |state| {
            state.command_space = Some(second);
            state.menu_bar_space = Some(second);
        },
    ));
    assert_eq!(reactor.workspace_command_space(), Some(second));
    for focus_only in [true, false] {
        while tabs.try_recv().is_ok() {}
        if focus_only {
            LayoutManager::refresh_stack_tabs(&mut reactor, first);
        } else {
            reactor.arrange_test(false, None);
        }
        let fullscreen =
            std::iter::from_fn(|| tabs.try_recv().ok()).find_map(|(_, event)| match event {
                stack_line::Event::GroupsUpdated {
                    space_id,
                    active_workspace_for_space_has_fullscreen,
                    ..
                } if space_id == first => Some(active_workspace_for_space_has_fullscreen),
                _ => None,
            });
        assert_eq!(fullscreen, Some(true), "focus-only: {focus_only}");
    }
}

#[test]
fn dragging_a_stack_tab_reorders_the_published_stack() {
    for mode in [LayoutMode::Traditional, LayoutMode::Stack] {
        let (mut apps, mut reactor, mut tabs, _) = stacked_reactor(false);
        if mode == LayoutMode::Stack {
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            apps.simulate_until_quiet(&mut reactor);
        }
        let order = |groups: Option<Vec<stack_line::GroupInfo>>| {
            let groups = groups.unwrap();
            let group = groups.iter().max_by_key(|g| g.tabs.len()).unwrap();
            group.tabs.iter().map(|t| t.window_id).collect::<Vec<_>>()
        };
        LayoutManager::refresh_stack_tabs(&mut reactor, SpaceId::new(1));
        let before = order(last_groups(&mut tabs));
        assert_eq!(before.len(), 3, "{mode:?}");
        reactor.handle_event(Event::Command(Command::Layout(LayoutCommand::MoveStackTab {
            window: before[0].into(),
            target: before[2].into(),
        })));
        apps.simulate_until_quiet(&mut reactor);
        let mut expected = before.clone();
        expected.rotate_left(1);
        assert_eq!(order(last_groups(&mut tabs)), expected, "{mode:?}");
    }
}

#[test]
fn topology_revocation_protects_windows_before_queued_invalidation_is_delivered() {
    let (mut reactor, wid, wsid, space, _, frame) = reactor_with_window_on_space1();
    // Use the real authority's shared record, but intentionally delay its queued
    // invalidation behind stale AX, WindowServer and controller observations.
    let (events, mut invalidations) = actor::channel();
    let (wm, _) = actor::channel();
    let (spaces, sender) = crate::actor::spaces::SpacesActor::new_for_tests(events, wm);
    let (controller, _) = actor::channel();
    reactor.handle_event(Event::RegisterSenders {
        wm: controller,
        spaces: sender.clone(),
        topology_guard: spaces.topology_guard(),
    });
    reactor.space_state.revision = 0;
    sender.send(crate::actor::spaces::Event::SystemWillSleep);
    let mut running = std::pin::pin!(spaces.run());
    let mut context = std::task::Context::from_waker(std::task::Waker::noop());
    assert!(std::future::Future::poll(running.as_mut(), &mut context).is_pending());
    let invalidation = invalidations.try_recv().unwrap().1;
    let before = reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows);
    for event in [
        Event::WindowServerAppeared(wsid, space, SpaceEventKind::User),
        Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User),
        Event::WindowInvalidated(wid, super::WindowInvalidationSource::InvalidUiElement),
        Event::WindowDestroyed(wid),
        Event::WindowClosed(wsid),
        Event::WindowServerHidden(wsid),
        Event::WindowFrameChanged(
            wid,
            CGRect::new(CGPoint::new(4000., 4000.), frame.size),
            None,
            Requested(false),
            None,
        ),
        Event::Command(Command::Layout(LayoutCommand::ToggleWindowFloating)),
    ] {
        reactor.handle_loop_event(event);
        assert!(reactor.state.windows.contains_window(wid));
        assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space));
        assert_eq!(
            reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows),
            before
        );
    }
    let mut stale = reactor.space_state.clone();
    stale.screens.clear();
    reactor.handle_loop_event(Event::SpaceStateChanged(stale));
    assert!(
        !reactor.space_state.screens.is_empty(),
        "an older snapshot cannot release the quarantine"
    );
    assert!(reactor.refreshes_blocked());
    assert!(!reactor.arrange_test(false, None));
    reactor.handle_loop_event(invalidation);
    assert!(reactor.refreshes_blocked());
    // Even a fresh native revision cannot authorize old geometry while its membership
    // is incomplete. A newly registered app must inherit the same revoked authority.
    let mut recovered = reactor.space_state.clone();
    let target = SpaceId::new(99);
    recovered.authoritative = true;
    recovered.screens[0].space = Some(target);
    recovered.display_space_ids.clear();
    recovered
        .display_space_ids
        .insert(recovered.screens[0].display_uuid.clone(), vec![target]);
    recovered.active_spaces = [target].into_iter().collect();
    recovered.display_set_changed = true;
    recovered.should_force_refresh_layout = true;
    recovered.membership_complete = false;
    recovered.active_window_spaces.clear();
    reactor.handle_loop_event(Event::SpaceStateChanged(recovered.clone()));
    assert!(reactor.refreshes_blocked());
    let mut apps = Apps::new();
    reactor.handle_events(apps.make_app(999, vec![]));
    assert!(!reactor.app_manager.apps[&999].handle.can_write_frames());
    // A complete same-revision sample replaces pending observations and releases the hold.
    recovered.membership_complete = true;
    recovered.active_window_spaces.insert(wsid, target);
    reactor.handle_loop_event(Event::SpaceStateChanged(recovered));
    assert!(!reactor.refreshes_blocked());
    assert!(reactor.app_manager.apps[&999].handle.can_write_frames());
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(target));
    assert!(reactor.state.windows.contains_window(wid));
}

/// Two displays on one Space each: D1 holds A and B in workspace 0 and E in workspace 1; D2
/// holds C and D in workspace 0 and F in workspace 2. D2 is unplugged (macOS merges every window
/// onto D1's Space) and plugged back in under a new Space id.
fn unplug_and_replug_second_display(
    between: impl FnOnce(&mut Reactor, &[WindowId; 6], SpaceId),
) -> (Reactor, [WindowId; 6], SpaceId, SpaceId) {
    let mut reactor = test_reactor_with_workspace_count(3);
    with_the_record_off(&mut reactor);
    let (a, b, returned) = (SpaceId::new(901), SpaceId::new(902), SpaceId::new(903));
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 800.));
    let right = CGRect::new(CGPoint::new(1000., 0.), left.size);
    reactor.handle_loop_event(space_state_event_with(
        vec![left, right],
        vec![Some(a), Some(b)],
        |s| {
            s.display_set_changed = true;
            s.membership_complete = true;
        },
    ));
    let display = reactor.space_state.screens[1].display_uuid.clone();
    reactor.add_test_app(91);
    let place = |reactor: &mut Reactor, idx, space, frame, workspace| {
        let wid = WindowId::new(91, idx);
        reactor.add_test_window(wid, WindowServerId::new(910_000 + idx), Some(space), frame);
        reactor.assign_test_window_to_active_workspace(space, wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        if workspace != 0 {
            reactor.handle_test_workspace_command(space, &LayoutCommand::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(workspace),
                follow: false,
                window_id: Some(wid.idx.get()),
            });
        }
        wid
    };
    let windows = [
        place(&mut reactor, 1, a, left, 0),
        place(&mut reactor, 2, a, left, 0),
        place(&mut reactor, 3, a, left, 1),
        place(&mut reactor, 4, b, right, 0),
        place(&mut reactor, 5, b, right, 0),
        place(&mut reactor, 6, b, right, 2),
    ];
    let native = |reactor: &Reactor, space: Option<SpaceId>| {
        for wid in &windows {
            let wsid = reactor.test_window_server_id(*wid);
            window_server::set_window_spaces_override(wsid, space.map(|s| vec![s.get()]));
            window_server::set_window_ordered_in_override(wsid, space.map(|_| true));
        }
    };

    native(&reactor, Some(a));
    reactor.handle_loop_event(space_state_event_with(vec![left], vec![Some(a)], |s| {
        s.display_set_changed = true;
        s.membership_complete = true;
        for wid in &windows {
            s.active_window_spaces.insert(WindowServerId::new(910_000 + wid.idx.get()), a);
        }
    }));
    native(&reactor, None);
    between(&mut reactor, &windows, a);

    let back = &windows[3..];
    for wid in back {
        let wsid = reactor.test_window_server_id(*wid);
        window_server::set_window_spaces_override(wsid, Some(vec![returned.get()]));
        window_server::set_window_ordered_in_override(wsid, Some(true));
    }
    let mut screens = make_screen_snapshots(vec![left, right], vec![Some(a), Some(returned)]);
    screens[1].id = crate::sys::screen::ScreenId::new(99);
    screens[1].display_uuid = display;
    let mut snapshot = forwarded_space_state(screens);
    snapshot.display_set_changed = true;
    snapshot.membership_complete = true;
    snapshot.space_remaps.push((b, returned));
    for (index, wid) in windows.iter().enumerate() {
        let space = if index >= 3 { returned } else { a };
        snapshot
            .active_window_spaces
            .insert(WindowServerId::new(910_000 + wid.idx.get()), space);
    }
    reactor.handle_loop_event(Event::SpaceStateChanged(snapshot));
    native(&reactor, None);
    (reactor, windows, a, returned)
}

fn workspace_position(reactor: &mut Reactor, wid: WindowId) -> Option<(SpaceId, usize)> {
    let space = reactor.assigned_space_for_window_id(wid)?;
    let workspace = reactor.test_workspace_for_window(space, wid)?;
    let position = reactor.test_workspace_ids(space).iter().position(|id| *id == workspace)?;
    Some((space, position))
}

#[test]
fn unplugged_display_windows_land_on_matching_workspaces_and_return_to_them() {
    let mut on_unplug = Vec::new();
    let (mut reactor, windows, survivor, returned) =
        unplug_and_replug_second_display(|reactor, windows, _| {
            on_unplug = windows.iter().map(|wid| workspace_position(reactor, *wid)).collect();
        });
    // The unplug kept each window's workspace position on the surviving display.
    assert_eq!(on_unplug, vec![
        Some((survivor, 0)),
        Some((survivor, 0)),
        Some((survivor, 1)),
        Some((survivor, 0)),
        Some((survivor, 0)),
        Some((survivor, 2)),
    ]);
    // The return restored the replugged display's windows, including the hidden workspace.
    let positions: Vec<_> =
        windows.iter().map(|wid| workspace_position(&mut reactor, *wid)).collect();
    assert_eq!(positions, vec![
        Some((survivor, 0)),
        Some((survivor, 0)),
        Some((survivor, 1)),
        Some((returned, 0)),
        Some((returned, 0)),
        Some((returned, 2)),
    ]);
}

#[test]
fn a_placement_made_while_the_display_was_away_beats_the_remembered_position() {
    let (mut reactor, windows, survivor, returned) =
        unplug_and_replug_second_display(|reactor, windows, survivor| {
            // The user moves F, remembered at workspace 2, to workspace 1 while D2 is away.
            reactor.handle_test_workspace_command(
                survivor,
                &LayoutCommand::MoveWindowToWorkspace {
                    workspace: WorkspaceSelector::Index(1),
                    follow: false,
                    window_id: Some(windows[5].idx.get()),
                },
            );
            assert_eq!(workspace_position(reactor, windows[5]), Some((survivor, 1)));
        });
    let (space, position) = workspace_position(&mut reactor, windows[5]).unwrap();
    assert_eq!(space, returned);
    assert_ne!(
        position, 2,
        "the user's placement must not be undone by the remembered one"
    );
    assert_eq!(workspace_position(&mut reactor, windows[2]), Some((survivor, 1)));
}

#[test]
fn disconnect_does_not_erase_display_layout_memory() {
    let mut reactor = test_reactor_with_workspace_count(2);
    let (a, b, returned) = (SpaceId::new(901), SpaceId::new(902), SpaceId::new(903));
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 800.));
    let right = CGRect::new(CGPoint::new(1000., 0.), left.size);
    reactor.handle_loop_event(space_state_event_with(
        vec![left, right],
        vec![Some(a), Some(b)],
        |s| {
            s.display_set_changed = true;
            s.membership_complete = true;
        },
    ));
    let display = reactor.space_state.screens[1].display_uuid.clone();
    let wid = WindowId::new(91, 1);
    let wsid = WindowServerId::new(910_001);
    reactor.add_test_app(wid.pid);
    reactor.add_test_window(wid, wsid, Some(b), right);
    reactor.assign_test_window_to_active_workspace(b, wid);
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(b, wid));
    let workspaces = reactor.test_workspace_ids(b);
    reactor.handle_test_workspace_command(b, &LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: true,
        window_id: Some(wid.idx.get()),
    });
    assert_eq!(reactor.test_workspace_for_window(b, wid), Some(workspaces[1]));
    assert_eq!(reactor.test_active_workspace_windows(b), vec![wid]);
    assert!(has_window_in_layout(&mut reactor, b, right, wid));
    let before = active_container_tree(&reactor, b);
    assert!(before.children.iter().any(|child| child.window_id.is_some()));
    window_server::set_window_spaces_override(wsid, Some(vec![b.get()]));
    window_server::set_window_ordered_in_override(wsid, Some(true));
    reactor.handle_loop_event(space_state_event_with(vec![left], vec![Some(a)], |s| {
        s.display_set_changed = true;
        s.membership_complete = true;
    }));
    assert_eq!(reactor.space_state.screens.len(), 1);
    assert_eq!(
        reactor.layout_manager.layout_engine.last_space_for_display_uuid(&display),
        Some(b)
    );
    assert_eq!(reactor.test_workspace_ids(b), workspaces);
    assert_eq!(reactor.test_workspace_for_window(b, wid), Some(workspaces[1]));
    let saved = reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows);
    let loaded = LayoutEngine::deserialize_from_str(&saved).unwrap();
    assert_eq!(loaded.last_space_for_display_uuid(&display), Some(b));

    let mut screens = make_screen_snapshots(vec![left, right], vec![Some(a), Some(returned)]);
    screens[1].id = crate::sys::screen::ScreenId::new(99);
    screens[1].display_uuid = display.clone();
    let mut snapshot = forwarded_space_state(screens);
    snapshot.display_set_changed = true;
    snapshot.membership_complete = true;
    snapshot.space_remaps.push((b, returned));
    snapshot.active_window_spaces.insert(wsid, returned);
    window_server::set_window_spaces_override(wsid, Some(vec![returned.get()]));
    reactor.handle_loop_event(Event::SpaceStateChanged(snapshot));
    window_server::set_window_spaces_override(wsid, None);
    window_server::set_window_ordered_in_override(wsid, None);
    assert_eq!(reactor.test_workspace_ids(returned), workspaces);
    assert_eq!(
        reactor.test_workspace_for_window(returned, wid),
        Some(workspaces[1])
    );
    assert_eq!(reactor.test_active_workspace_windows(returned), vec![wid]);
    assert_eq!(active_container_tree(&reactor, returned), before);
    assert_eq!(
        reactor.layout_manager.layout_engine.last_space_for_display_uuid(&display),
        Some(returned)
    );
}

fn stack_members(
    node: &rift_protocol::ContainerTreeNode,
) -> Vec<(rift_protocol::LayoutKind, Vec<u32>)> {
    let mut result = Vec::new();
    if let Some(
        kind @ (rift_protocol::LayoutKind::HorizontalStack
        | rift_protocol::LayoutKind::VerticalStack),
    ) = node.layout_kind
    {
        let windows: Vec<_> = node
            .children
            .iter()
            .filter_map(|child| child.window_id)
            .map(|wid| wid.idx)
            .collect();
        if !windows.is_empty() {
            result.push((kind, windows));
        }
    }
    for child in &node.children {
        result.extend(stack_members(child));
    }
    result
}

// Ported from rift-plus's display-attach stack regression: accepted native
// membership really moves all four windows away and then returns them.
#[test]
fn authoritative_display_membership_round_trip_preserves_ordered_stack() {
    for case in [
        "native fullscreen",
        "all",
        "partial",
        "closed",
        "new member",
        "user edit",
        "resized",
        "native resize",
        "focus navigation",
        "survivor focus",
        "workspace navigation",
    ] {
        let (mut apps, mut reactor) = test_context();
        with_the_record_off(&mut reactor);
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let right = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(2560., 1440.));
        let (origin, destination) = (SpaceId::new(1), SpaceId::new(2));
        apps.make_app_and_settle_on_screen(&mut reactor, left, origin, 91, make_windows(4));
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Traditional,
        });
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_test_layout_command(LayoutCommand::Ascend);
        reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
        apps.simulate_until_quiet(&mut reactor);
        let before_tree = active_container_tree(&reactor, origin);
        let before = stack_members(&before_tree);
        assert_eq!(before.len(), 1);
        assert_eq!(
            before[0].1.len(),
            4,
            "fixture must contain all four ordered stack members"
        );
        if case == "native fullscreen" {
            let wid = WindowId::new(91, 1);
            let wsid = reactor.test_window_server_id(wid);
            let fullscreen = SpaceId::new(0x400000001);
            window_server_appeared(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
            assert!(!has_window_in_layout(&mut reactor, origin, left, wid));
            window_server_appeared(&mut reactor, wsid, origin, SpaceEventKind::User);
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(
                active_container_tree(&reactor, origin),
                before_tree,
                "native fullscreen must restore its original slot"
            );
            continue;
        }
        let mut windows: Vec<_> = (1..=4).map(|idx| WindowId::new(91, idx)).collect();
        let departing: Vec<_> = windows
            .iter()
            .copied()
            .filter(|wid| match case {
                "partial" | "native resize" => wid.idx.get() != 1,
                "survivor focus" => wid.idx.get() > 2,
                _ => true,
            })
            .collect();
        let mut survivor_focus = None;
        for returning in [false, true] {
            if returning && case == "focus navigation" {
                reactor.handle_test_layout_command(LayoutCommand::NextWindow);
            }
            if returning && case == "workspace navigation" {
                reactor.handle_test_workspace_command(
                    destination,
                    &LayoutCommand::SwitchToWorkspace(0),
                );
            }
            if returning && case == "native resize" {
                let wid = windows[0];
                let old = reactor.state.windows.window(wid).unwrap().frame_monotonic;
                let new = CGRect::new(
                    old.origin,
                    CGSize::new(old.size.width - 100., old.size.height - 50.),
                );
                reactor.handle_loop_event(Event::WindowFrameChanged(
                    wid,
                    new,
                    None,
                    Requested(false),
                    Some(MouseState::Up),
                ));
                assert!(!reactor.is_in_drag());
            }
            if returning && case == "closed" {
                let closed = windows.pop().unwrap();
                reactor
                    .handle_loop_event(Event::WindowClosed(reactor.test_window_server_id(closed)));
                assert!(reactor.state.windows.window(closed).is_none());
                apps.windows.remove(&closed);
            }
            if returning && case == "user edit" {
                reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                    workspace: None,
                    mode: LayoutMode::Bsp,
                });
            }
            if returning && case == "new member" {
                let wid = WindowId::new(91, 5);
                let wsid = WindowServerId::new(910_005);
                reactor.add_test_window(wid, wsid, Some(origin), left);
                apps.windows.insert(wid, TestWindowState {
                    frame: left,
                    ..Default::default()
                });
                reactor.assign_test_window_to_active_workspace(origin, wid);
                reactor.handle_test_layout_event(LayoutEvent::WindowAdded(origin, wid));
                windows.push(wid);
            }
            let mut frame = left;
            if returning && case == "resized" {
                frame.size = CGSize::new(1200., 800.);
            }
            let mut snapshot =
                forwarded_space_state(make_screen_snapshots(vec![frame, right], vec![
                    Some(origin),
                    Some(destination),
                ]));
            snapshot.display_set_changed = !returning;
            snapshot.should_force_refresh_layout = true;
            snapshot.membership_complete = true;
            let shown = |wid| {
                if returning || !departing.contains(&wid) {
                    origin
                } else {
                    destination
                }
            };
            for &wid in &windows {
                let space = shown(wid);
                let wsid = reactor.test_window_server_id(wid);
                window_server::set_window_spaces_override(wsid, Some(vec![space.get()]));
                snapshot.active_window_spaces.insert(wsid, space);
            }
            let repeated = (case == "survivor focus" && !returning).then(|| snapshot.clone());
            reactor.handle_loop_event(Event::SpaceStateChanged(snapshot));
            apps.simulate_until_quiet(&mut reactor);
            for &wid in &windows {
                window_server::set_window_spaces_override(reactor.test_window_server_id(wid), None);
                assert_eq!(
                    reactor.assigned_space_for_window_id(wid),
                    Some(shown(wid)),
                    "{case}"
                );
            }
            if let Some(mut repeated) = repeated {
                reactor.handle_event(Event::ActiveDisplayChanged {
                    menu_bar_space: Some(origin),
                    command_space: Some(origin),
                });
                reactor.handle_event(Event::WindowServerFocusChanged(windows[0], origin));
                // A stack reveals only its selected member to Next/PrevWindow, so move
                // along the stack's own axis to select the other survivor.
                reactor.handle_test_layout_command(LayoutCommand::MoveFocus(match before[0].0 {
                    rift_protocol::LayoutKind::HorizontalStack => Direction::Right,
                    _ => Direction::Down,
                }));
                apps.simulate_until_quiet(&mut reactor);
                survivor_focus = reactor.layout_manager.layout_engine.selected_window(origin);
                assert_eq!(
                    survivor_focus,
                    Some(windows[1]),
                    "navigation must actually select the other surviving member"
                );
                let navigated = active_container_tree(&reactor, origin);
                for (&wsid, &space) in &repeated.active_window_spaces {
                    window_server::set_window_spaces_override(wsid, Some(vec![space.get()]));
                }
                repeated.display_set_changed = false;
                reactor.handle_loop_event(Event::SpaceStateChanged(repeated));
                apps.simulate_until_quiet(&mut reactor);
                for &wid in &windows {
                    window_server::set_window_spaces_override(
                        reactor.test_window_server_id(wid),
                        None,
                    );
                }
                assert_eq!(
                    active_container_tree(&reactor, origin),
                    navigated,
                    "unchanged forced inventory must preserve the surviving members' selected tree"
                );
            }
            if !returning && !matches!(case, "partial" | "native resize" | "survivor focus") {
                assert!(
                    stack_members(&active_container_tree(&reactor, origin)).is_empty(),
                    "all windows must actually leave the original stack"
                );
            }
        }
        let tree = active_container_tree(&reactor, origin);
        if case == "survivor focus" {
            assert_eq!(
                reactor.layout_manager.layout_engine.selected_window(origin),
                survivor_focus,
                "real returns must preserve the user's surviving selection"
            );
        }
        if matches!(
            case,
            "all" | "partial" | "native resize" | "focus navigation" | "workspace navigation"
        ) {
            assert_eq!(
                tree, before_tree,
                "tree, weights, selection and node identities: {case}"
            );
        }
        if case == "user edit" {
            assert_eq!(
                reactor.layout_manager.layout_engine.active_layout_mode_at(origin),
                LayoutMode::Bsp
            );
            assert!(
                stack_members(&tree).is_empty(),
                "native return must retain explicit user edits"
            );
        } else {
            let after = stack_members(&tree);
            assert_eq!(after.len(), 1, "{case}");
            assert_eq!(after[0].0, before[0].0, "{case}");
            let expected: Vec<_> = before[0]
                .1
                .iter()
                .copied()
                .filter(|idx| case != "closed" || *idx != 4)
                .collect();
            assert_eq!(
                after[0]
                    .1
                    .iter()
                    .copied()
                    .filter(|idx| case != "new member" || *idx != 5)
                    .collect::<Vec<_>>(),
                expected,
                "{case}"
            );
            assert_eq!(
                after[0].1.len(),
                windows.len(),
                "no missing or ghost members: {case}"
            );
            assert_eq!(
                reactor.test_active_workspace_windows(origin).len(),
                windows.len(),
                "{case}"
            );
            if case == "resized" {
                assert_eq!(tree.frame.size, rift_protocol::Size {
                    width: 1200.,
                    height: 800.
                });
            }
        }
    }
}

#[test]
fn simultaneous_display_membership_swap_preserves_both_original_layouts() {
    let (mut apps, mut reactor) = test_context();
    with_the_record_off(&mut reactor);
    let frames = [
        CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.)),
        CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1920., 1080.)),
    ];
    let spaces = [SpaceId::new(1), SpaceId::new(2)];
    reactor.handle_event(space_state_event(frames.to_vec(), spaces.map(Some).to_vec()));
    let groups = [
        (1..=4).map(|idx| WindowId::new(92, idx)).collect::<Vec<_>>(),
        (1..=4).map(|idx| WindowId::new(93, idx)).collect::<Vec<_>>(),
    ];
    for (side, windows) in groups.iter().enumerate() {
        for &wid in windows {
            let wsid = WindowServerId::new(wid.pid as u32 * 10_000 + wid.idx.get());
            window_server::set_window_spaces_override(wsid, Some(vec![spaces[side].get()]));
        }
        let mut infos = make_windows(windows.len());
        for info in &mut infos {
            info.frame.origin = frames[side].origin;
        }
        reactor.handle_events(apps.make_app_with_opts(
            windows[0].pid,
            infos,
            Some(windows[0]),
            false,
            true,
        ));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::ActiveDisplayChanged {
            menu_bar_space: Some(spaces[side]),
            command_space: Some(spaces[side]),
        });
        reactor.handle_event(Event::WindowServerFocusChanged(windows[0], spaces[side]));
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Traditional,
        });
        if side == 1 {
            reactor.handle_test_layout_command(LayoutCommand::ToggleOrientation);
            reactor.handle_test_layout_command(LayoutCommand::NextWindow);
            reactor.handle_test_layout_command(LayoutCommand::ResizeWindowBy { amount: 0.1 });
        }
        reactor.handle_test_layout_command(LayoutCommand::Ascend);
        reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
        apps.simulate_until_quiet(&mut reactor);
        for &wid in windows {
            assert_eq!(reactor.assigned_space_for_window_id(wid), Some(spaces[side]));
        }
    }
    let before = spaces.map(|space| active_container_tree(&reactor, space));
    assert!(
        before
            .iter()
            .all(|tree| stack_members(tree).iter().any(|(_, windows)| windows.len() == 4)),
        "both original layouts must contain a real four-window stack"
    );
    for returning in [false, true] {
        let mut snapshot = forwarded_space_state(make_screen_snapshots(
            frames.to_vec(),
            spaces.map(Some).to_vec(),
        ));
        snapshot.display_set_changed = !returning;
        snapshot.should_force_refresh_layout = true;
        snapshot.membership_complete = true;
        for (side, windows) in groups.iter().enumerate() {
            let target = spaces[if returning { side } else { 1 - side }];
            for &wid in windows {
                let wsid = reactor.test_window_server_id(wid);
                window_server::set_window_spaces_override(wsid, Some(vec![target.get()]));
                snapshot.active_window_spaces.insert(wsid, target);
            }
        }
        reactor.handle_loop_event(Event::SpaceStateChanged(snapshot));
        apps.simulate_until_quiet(&mut reactor);
        for (side, windows) in groups.iter().enumerate() {
            let target = spaces[if returning { side } else { 1 - side }];
            for &wid in windows {
                assert_eq!(reactor.assigned_space_for_window_id(wid), Some(target));
            }
            assert_eq!(reactor.test_active_workspace_windows(target).len(), 4);
        }
    }
    for (side, windows) in groups.iter().enumerate() {
        for &wid in windows {
            window_server::set_window_spaces_override(reactor.test_window_server_id(wid), None);
        }
        assert_eq!(
            active_container_tree(&reactor, spaces[side]),
            before[side],
            "both workspace trees, ordering, selection and weights must survive the full swap"
        );
    }
}

#[test]
fn rejected_config_preserves_live_graph_and_mode_migration_preserves_dormant_members() {
    let (_, mut reactor, a, b) = two_displays(Default::default());
    reactor.handle_event(space_state_event(vec![shared_left(), shared_right()], vec![
        Some(a),
        Some(SpaceId::new(3)),
    ]));
    let original = reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows);
    let mut invalid = reactor.config.clone();
    invalid.virtual_workspaces.default_workspace_count = 0;
    let mut changes = Changes::default();
    assert!(reactor.dispatch(Event::ConfigUpdated(invalid), &mut changes).is_err());
    reactor.finish(changes, None, None);
    assert_eq!(
        reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows),
        original
    );
    let mut invalid = reactor.config.clone();
    invalid.virtual_workspaces.workspace_names = vec!["Main".into(); 3];
    let mut changes = Changes::default();
    assert!(reactor.dispatch(Event::ConfigUpdated(invalid), &mut changes).is_err());
    reactor.finish(changes, None, None);
    assert_eq!(
        reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows),
        original
    );
    let dormant = reactor.test_workspace_ids(b);
    let assignments: Vec<_> = reactor.state.windows.iter_workspace_assignments().collect();
    for mode in [
        crate::common::config::WorkspaceMode::Global,
        crate::common::config::WorkspaceMode::PerDisplay,
    ] {
        let mut config = reactor.config.clone();
        config.virtual_workspaces.mode = mode;
        reactor.handle_event(Event::ConfigUpdated(config));
        assert_eq!(reactor.test_workspace_ids(b), dormant);
        let workspaces = reactor.layout_manager.layout_engine.workspaces();
        if mode == crate::common::config::WorkspaceMode::Global {
            let names: HashSet<_> = workspaces.catalog().map(|id| &workspaces[id].name).collect();
            assert_eq!(names.len(), workspaces.catalog().count());
        }
        assert_eq!(
            reactor.state.windows.iter_workspace_assignments().collect::<Vec<_>>(),
            assignments
        );
    }
}

#[test]
fn shared_display_departure_restores_only_the_recorded_native_context() {
    let (_, mut reactor, a, b) = two_displays(shared_settings());
    let id = reactor.test_workspace_ids(b)[0];
    let other = SpaceId::new(3);
    let screens =
        |right| space_state_event(vec![shared_left(), shared_right()], vec![Some(a), Some(right)]);
    reactor.handle_event(screens(other));
    let dormant = reactor.test_workspace_ids(other);
    reactor.handle_event(screens(b));
    reactor.handle_event(space_state_event(vec![shared_left()], vec![Some(a)]));
    assert_eq!(reactor.layout_manager.layout_engine.workspaces()[id].space, a);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().workspace_ids(other),
        dormant
    );
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(other)],
        |s| {
            s.display_space_ids.insert("test-display-1".into(), vec![b, other]);
        },
    ));
    assert_eq!(reactor.layout_manager.layout_engine.workspaces()[id].space, a);
    reactor.handle_event(screens(b));
    assert_eq!(reactor.layout_manager.layout_engine.workspaces()[id].space, b);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(b),
        Some(id)
    );
}

#[test]
fn shared_window_transfer_keeps_logical_target_through_stale_native_membership() {
    let (_, mut reactor, a, b) = two_displays(shared_settings());
    let window = WindowId::new(1, 1);
    let wsid = reactor.test_window_server_id(window);
    let target = reactor.test_workspace_ids(b)[0];
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(2),
        follow: false,
        window_id: Some(1),
    });
    // Incomplete evidence at the target and complete evidence at the old Space
    // must both preserve the logical move and its unconfirmed native intent.
    for (complete, observed) in [(false, b), (true, a), (true, b)] {
        reactor.handle_event(space_state_event_with(
            vec![shared_left(), shared_right()],
            vec![Some(a), Some(b)],
            |s| {
                s.membership_complete = complete;
                s.active_window_spaces.insert(wsid, observed);
            },
        ));
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(target));
        assert_eq!(
            reactor.state.windows.record(window).unwrap().pending_transfer().is_none(),
            complete && observed == b
        );
    }
}

/// Shared fixture: four workspaces, workspace 0 (two windows) moved to the right display.
fn shared_two_display_fixture() -> (
    Apps,
    Reactor,
    Vec<crate::model::VirtualWorkspaceId>,
    [WindowServerId; 2],
) {
    let (mut apps, mut reactor, _, _) = two_displays(shared_settings());
    make_active_app(&mut apps, &mut reactor, 2, make_windows(1), None);
    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::MoveWorkspaceToDisplay {
            selector: DisplaySelector::Index(1),
            wrap_around: false,
        },
    )));
    apps.simulate_until_quiet(&mut reactor);
    let ids = reactor.layout_manager.layout_engine.workspaces().catalog().collect();
    let wsids = [1, 2].map(|pid| reactor.test_window_server_id(WindowId::new(pid, 1)));
    (apps, reactor, ids, wsids)
}

fn shared_left() -> CGRect { CGRect::new(CGPoint::ZERO, CGSize::new(1000., 900.)) }
fn shared_right() -> CGRect { CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1600., 1000.)) }

#[test]
fn retrying_native_transfer_does_not_reveal_an_inactive_virtual_workspace() {
    let (a, b) = (SpaceId::new(1), SpaceId::new(2));
    let (mut apps, mut reactor, ids, wsids) = shared_two_display_fixture();
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(2));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces().active_workspace(b),
        Some(ids[2])
    );
    for window in [WindowId::new(1, 1), WindowId::new(2, 1)] {
        assert!(!shared_right().contains(apps.windows[&window].frame.mid()));
    }
    // The second accepted snapshot changes only command-display context and
    // normally requests no arrangement; a retry still must restore parking.
    for _ in 0..2 {
        reactor.handle_event(space_state_event_with(
            vec![shared_left(), shared_right()],
            vec![Some(a), Some(b)],
            |state| {
                state.membership_complete = true;
                for wsid in wsids {
                    state.active_window_spaces.insert(wsid, a);
                }
            },
        ));
        apps.simulate_until_quiet(&mut reactor);
    }
    for window in [WindowId::new(1, 1), WindowId::new(2, 1)] {
        assert!(
            !shared_right().contains(apps.windows[&window].frame.mid()),
            "retry revealed {window:?} from the inactive workspace"
        );
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[0]));
    }
}

#[test]
fn single_display_remap_replaces_an_already_initialized_catalog() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        mode: crate::common::config::WorkspaceMode::Global,
        default_workspace_count: 4,
        workspace_names: (1..=4).map(|index| index.to_string()).collect(),
        ..Default::default()
    };
    let a = SpaceId::new(801);
    let b = SpaceId::new(802);
    let frame = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));

    let mut reactor = test_reactor_with_workspace_settings(&settings);
    let mut show = |space, inventory, replacement| {
        reactor.handle_event(space_state_event_with(vec![frame], vec![Some(space)], |state| {
            state.display_space_ids.insert("test-display-0".into(), inventory);
            state.membership_complete = true;
            if replacement {
                state.space_remaps.push((a, b));
            }
        }));
        reactor.query_workspaces(None)
    };
    let original = show(a, vec![a, b], false);
    let independent = show(b, vec![a, b], false);
    assert_ne!(original[0].workspace_id, independent[0].workspace_id);

    for _ in 0..2 {
        let queried = show(b, vec![b], true);
        assert_eq!(queried.len(), 4);
        for (actual, expected) in queried.iter().zip(&original) {
            assert_eq!(actual.workspace_id, expected.workspace_id);
            assert_eq!(actual.is_active, expected.is_active);
        }
    }
}

#[test]
fn closing_an_unvisited_native_desktop_preserves_the_current_workspace_catalog() {
    let settings = crate::common::config::VirtualWorkspaceSettings {
        mode: crate::common::config::WorkspaceMode::Global,
        default_workspace_count: 4,
        workspace_names: (1..=4).map(|index| index.to_string()).collect(),
        ..Default::default()
    };
    let mut reactor = test_reactor_with_workspace_settings(&settings);
    let frame = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let (current, other) = (SpaceId::new(801), SpaceId::new(802));
    let (window, wsid) = (WindowId::new(1, 1), WindowServerId::new(101));
    let snapshot = |native_spaces, window_space, removed| {
        space_state_event_with(vec![frame], vec![Some(current)], |state| {
            state.display_space_ids.insert("test-display-0".into(), native_spaces);
            state.membership_complete = true;
            state.should_force_refresh_layout = removed;
            if removed {
                state.destroyed_spaces.insert(other);
            }
            if let Some(space) = window_space {
                state.active_window_spaces.insert(wsid, space);
            }
        })
    };
    reactor.handle_event(snapshot(vec![current, other], Some(current), false));
    reactor.add_test_app(window.pid);
    reactor.add_test_window(window, wsid, Some(current), frame);
    let original = reactor.query_workspaces(None);
    assert_eq!(original.len(), 4);
    assert!(reactor.assign_test_window_to_workspace(current, window, original[0].workspace_id));
    reactor.mark_test_window_visible_in_space(wsid, current);

    // Moving a window to the other desktop can initialize it without ever showing it.
    window_server::set_window_spaces_override(wsid, Some(vec![other.get()]));
    reactor.handle_event(snapshot(vec![current, other], None, false));
    window_server::set_window_spaces_override(wsid, None);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(other));

    // macOS returns the window to the surviving desktop when the other one closes.
    window_server::set_window_spaces_override(wsid, Some(vec![current.get()]));
    reactor.handle_event(snapshot(vec![current], Some(current), true));
    window_server::set_window_spaces_override(wsid, None);
    let queried = reactor.query_workspaces(None);
    assert_eq!(
        queried.iter().map(|workspace| workspace.workspace_id).collect::<Vec<_>>(),
        original.iter().map(|workspace| workspace.workspace_id).collect::<Vec<_>>(),
    );
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(current));
}

#[test]
fn shared_destroyed_desktop_evacuates_even_when_its_display_stays_connected() {
    let (a, b, replacement) = (SpaceId::new(1), SpaceId::new(2), SpaceId::new(3));
    let (mut apps, mut reactor, ids, wsids) = shared_two_display_fixture();
    let mut config = reactor.config.clone();
    config.virtual_workspaces.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Index(2),
        layout: None,
        display: Some(vec!["test-display-1".into()]),
    }];
    reactor.handle_event(Event::ConfigUpdated(config));
    let balanced = reactor.layout_manager.layout_engine.workspaces();
    assert_eq!(balanced.workspace_ids(a), [ids[1], ids[3]]);
    assert_eq!(balanced.workspace_ids(b), [ids[0], ids[2]]);
    let mut survivor = reactor.space_state.screens[1].clone();
    // Clamshell transition from the log: the LG stays connected but borrows the
    // built-in desktop, and its original native desktop is destroyed.
    survivor.space = Some(a);
    survivor.frame.origin = CGPoint::ZERO;
    let mut snapshot = forwarded_space_state(vec![survivor.clone()]);
    snapshot.display_set_changed = true;
    snapshot.should_force_refresh_layout = true;
    snapshot.membership_complete = true;
    snapshot.destroyed_spaces.insert(b);
    snapshot.active_window_spaces.extend(wsids.map(|wsid| (wsid, a)));
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    apps.simulate_until_quiet(&mut reactor);
    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    for &id in &ids {
        assert_eq!(
            workspaces[id].space, a,
            "no workspace may remain on a destroyed desktop"
        );
    }
    for window in [WindowId::new(1, 1), WindowId::new(2, 1)] {
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[0]));
    }
    assert_eq!(workspaces[ids[0]].home_space, Some(b));

    // A later accepted sample identifies the external display's replacement.
    survivor.space = Some(replacement);
    let mut snapshot = forwarded_space_state(vec![survivor]);
    snapshot.display_space_ids.insert("test-display-0".into(), vec![a]);
    snapshot.space_remaps.push((b, replacement));
    snapshot.should_force_refresh_layout = true;
    snapshot.membership_complete = true;
    snapshot.active_window_spaces.extend(wsids.map(|wsid| (wsid, replacement)));
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    apps.simulate_until_quiet(&mut reactor);
    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    for &id in &[ids[0], ids[2]] {
        assert_eq!(
            workspaces[id].space, replacement,
            "{id:?} returns to its home display"
        );
    }
    assert_eq!(workspaces.active_workspace(replacement), Some(ids[0]));
    assert_eq!(
        workspaces.workspace_ids(a),
        [ids[1], ids[3]],
        "the built-in desktop is dormant, not destroyed"
    );
    assert_eq!(workspaces.catalog().count(), 4);
    for window in [WindowId::new(1, 1), WindowId::new(2, 1)] {
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[0]));
    }
}

#[test]
fn shared_display_returning_on_new_desktop_restores_its_workspaces() {
    let (a, b, b_new) = (SpaceId::new(1), SpaceId::new(2), SpaceId::new(3));
    let (mut apps, mut reactor, ids, wsids) = shared_two_display_fixture();
    reactor.handle_event(space_state_event_with(vec![], vec![], |s| {
        s.display_set_changed = true;
        s.membership_complete = true;
    }));
    reactor.handle_event(space_state_event_with(vec![shared_left()], vec![Some(a)], |s| {
        s.display_set_changed = true;
        s.membership_complete = true;
        // macOS migrates the lost display's desktop onto the remaining display.
        s.display_space_ids.insert("test-display-0".into(), vec![a, b]);
        for wsid in wsids {
            s.active_window_spaces.insert(wsid, a);
        }
    }));
    apps.simulate_until_quiet(&mut reactor);
    // The old desktop stays on the built-in display; the external returns on a new one.
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(b_new)],
        |s| {
            s.display_set_changed = true;
            s.membership_complete = true;
            s.display_space_ids.insert("test-display-0".into(), vec![a, b]);
            for wsid in wsids {
                s.active_window_spaces.insert(wsid, a);
            }
        },
    ));
    apps.simulate_until_quiet(&mut reactor);
    let ws = reactor.layout_manager.layout_engine.workspaces();
    for &id in [ids[0], ids[2], ids[3]].iter() {
        assert_eq!(ws[id].space, b_new);
    }
    assert_eq!(
        ws.active_workspace(b_new),
        Some(ids[0]),
        "shows what it showed before"
    );
    assert_eq!(ws.active_workspace(a), Some(ids[1]));
    assert_eq!(
        ws.catalog().count(),
        4,
        "no workspace is created for the new desktop"
    );
    for window in [WindowId::new(1, 1), WindowId::new(2, 1)] {
        let frame = reactor.state.windows.window(window).unwrap().frame_monotonic;
        assert!(
            shared_right().contains(frame.mid()),
            "{window:?} returns to the display"
        );
    }
}

#[test]
fn workspace_commands_follow_workspace_mode() {
    use crate::common::config::WorkspaceMode::{Global, PerDisplay};
    for mode in [Global, PerDisplay] {
        let mut settings = shared_settings();
        settings.mode = mode;
        settings.default_workspace_count = if mode == Global { 4 } else { 2 };
        let (_, mut reactor, a, b) = two_displays(settings);
        let ids: Vec<_> = reactor.layout_manager.layout_engine.workspaces().catalog().collect();
        reactor
            .layout_manager
            .layout_engine
            .workspaces_mut()
            .set_active_workspace(a, ids[1]);
        reactor.space_state.command_space = Some(a);
        reactor.handle_test_layout_command(LayoutCommand::NextWorkspace(None));
        if mode == Global {
            assert_eq!(reactor.raw_command_space(), Some(b));
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace(a),
                Some(ids[1])
            );
        } else {
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace(a),
                Some(ids[0])
            );
        }
        reactor.space_state.command_space = Some(b);
        reactor.handle_test_layout_command(LayoutCommand::PrevWorkspace(None));
        if mode == Global {
            assert_eq!(reactor.raw_command_space(), Some(a));
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace(b),
                Some(ids[2])
            );
        } else {
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace(b),
                Some(ids[3])
            );
        }
    }
}

#[test]
fn shared_history_navigation_never_targets_a_dormant_native_space() {
    let (a1, a2, b1) = (SpaceId::new(1), SpaceId::new(3), SpaceId::new(2));
    let (_, mut reactor, ids, _) = shared_two_display_fixture();
    reactor
        .layout_manager
        .layout_engine
        .workspaces_mut()
        .settings
        .workspace_auto_back_and_forth = true;
    let screens =
        |a| space_state_event(vec![shared_left(), shared_right()], vec![Some(a), Some(b1)]);
    reactor.space_state.command_space = Some(a1);
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(3));
    let workspaces = |r: &Reactor| r.layout_manager.layout_engine.workspaces().active_workspace(b1);
    assert_eq!(workspaces(&reactor), Some(ids[3]));
    reactor.handle_event(screens(a2));
    reactor.space_state.command_space = Some(b1);
    for command in [
        LayoutCommand::SwitchToLastWorkspace,
        LayoutCommand::SwitchToWorkspace(3),
    ] {
        reactor.handle_test_layout_command(command);
        assert_eq!(reactor.raw_command_space(), Some(b1));
        assert_eq!(workspaces(&reactor), Some(ids[3]));
    }
    reactor.handle_event(screens(a1));
    reactor.space_state.command_space = Some(b1);
    reactor.handle_test_layout_command(LayoutCommand::SwitchToLastWorkspace);
    assert_eq!(
        reactor.raw_command_space(),
        Some(a1),
        "retained history works again"
    );
}

#[test]
fn shared_fullscreen_exit_needs_native_evidence_and_follows_its_workspace() {
    let (a, a2, b) = (SpaceId::new(1), SpaceId::new(3), SpaceId::new(2));
    let fullscreen = SpaceId::new(0x400000000 + b.get());
    let (mut apps, mut reactor, ids, wsids) = shared_two_display_fixture();
    let window = WindowId::new(1, 1);
    let snapshot = |a, b, fs: bool, visible: &[(WindowServerId, SpaceId)]| {
        space_state_event_with(vec![shared_left(), shared_right()], vec![a, b], |state| {
            state.membership_complete = true;
            state.fullscreen_spaces.extend(fs.then_some(fullscreen));
            state.active_window_spaces.extend(visible.iter().copied());
        })
    };
    let pending = |r: &Reactor| r.state.windows.record(window).unwrap().pending_transfer().unwrap();
    let on_right = |apps: &Apps| shared_right().contains(apps.windows[&window].frame.mid());
    window_server_appeared(&mut reactor, wsids[0], fullscreen, SpaceEventKind::Fullscreen);
    reactor.handle_event(snapshot(Some(a), None, true, &[]));
    // A pin moves the workspace to the laptop while its member is fullscreen.
    let mut config = reactor.config.clone();
    config.virtual_workspaces.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Index(0),
        layout: None,
        display: Some(vec!["test-display-0".into()]),
    }];
    reactor.handle_event(Event::ConfigUpdated(config));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces()[ids[0]].space,
        a
    );
    assert_eq!(
        pending(&reactor).status,
        crate::model::window_store::TransferStatus::Unavailable
    );
    assert!(on_right(&apps), "no frame write reaches a fullscreen window");
    reactor.handle_event(snapshot(Some(a2), Some(b), false, &[]));
    assert!(reactor.state.windows.is_window_native_fullscreen_suspended(window));
    // Exit while the owner is dormant: membership kept, placement deferred.
    reactor.handle_event(snapshot(Some(a2), Some(b), false, &[(wsids[0], b)]));
    window_server_destroyed(&mut reactor, wsids[0], fullscreen, SpaceEventKind::Fullscreen);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_none());
    assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[0]));
    assert_eq!(pending(&reactor).requested_space, a);
    assert!(on_right(&apps));
    // The owner returns: the same transfer resumes onto the laptop.
    reactor.handle_event(snapshot(Some(a), Some(b), false, &[(wsids[0], b)]));
    reactor.space_state.command_space = Some(a);
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
    apps.simulate_until_quiet(&mut reactor);
    assert!(shared_left().contains(apps.windows[&window].frame.mid()));
}

#[test]
fn another_displays_space_changes_never_move_workspaces_around_a_fullscreen_display() {
    let (a, a2, b) = (SpaceId::new(1), SpaceId::new(3), SpaceId::new(2));
    let fullscreen = SpaceId::new(0x400000000 + b.get());
    let (mut apps, mut reactor, ids, wsids) = shared_two_display_fixture();
    let [first, second] = [1, 2].map(|pid| WindowId::new(pid, 1));
    let model = |r: &Reactor| {
        let store = r.layout_manager.layout_engine.workspaces();
        let owners: Vec<_> = store.catalog().map(|id| (id, store[id].space)).collect();
        (
            owners,
            [first, second].map(|w| r.state.windows.workspace_for_window(w)),
        )
    };
    let before = model(&reactor);
    let snapshot =
        |screens: Vec<CGRect>, spaces, fs: bool, visible: &[(WindowServerId, SpaceId)]| {
            space_state_event_with(screens, spaces, |state| {
                state.membership_complete = true;
                state.fullscreen_spaces.extend(fs.then_some(fullscreen));
                state.display_space_ids.insert("test-display-0".into(), vec![a, a2]);
                state.display_space_ids.insert("test-display-1".into(), vec![b]);
                state.active_window_spaces.extend(visible.iter().copied());
            })
        };
    let both = || vec![shared_left(), shared_right()];
    window_server_appeared(&mut reactor, wsids[1], fullscreen, SpaceEventKind::Fullscreen);
    reactor.handle_event(snapshot(both(), vec![Some(a), None], true, &[]));
    apps.simulate_until_quiet(&mut reactor);
    let parked = apps.windows[&first].frame;
    // Left switches desktops, departs and returns while right stays fullscreen.
    for event in [
        snapshot(both(), vec![Some(a2), None], true, &[]),
        snapshot(vec![shared_right()], vec![None], true, &[]),
        snapshot(both(), vec![Some(a), None], true, &[]),
        snapshot(both(), vec![Some(a2), None], true, &[]),
    ] {
        reactor.handle_event(event);
        apps.simulate_until_quiet(&mut reactor);
        let current = model(&reactor);
        assert_eq!(&current.0[..before.0.len()], &before.0);
        assert_eq!(current.1, before.1);
        assert!(reactor.state.windows.is_window_native_fullscreen_suspended(second));
        assert_eq!(apps.windows[&first].frame, parked);
    }
    // Right exits while left shows another desktop; nothing else changes.
    reactor.handle_event(snapshot(both(), vec![Some(a2), Some(b)], false, &[
        (wsids[0], b),
        (wsids[1], b),
    ]));
    apps.simulate_until_quiet(&mut reactor);
    let current = model(&reactor);
    assert_eq!(&current.0[..before.0.len()], &before.0);
    assert_eq!(current.1, before.1);
    assert!(reactor.state.windows.native_fullscreen_record_for_window(second).is_none());
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces()[ids[0]].space,
        b
    );
    for window in [first, second] {
        assert!(has_window_in_layout(&mut reactor, b, shared_right(), window));
        assert!(shared_right().contains(apps.windows[&window].frame.mid()));
    }
}

#[test]
fn fullscreen_omission_is_inconclusive_and_completed_exits_do_not_resuspend() {
    for exit_by_membership in [false, true] {
        let (mut reactor, window, wsid, user, _, screen) = reactor_with_window_on_space1();
        let fullscreen = SpaceId::new(0x400000000 + user.get());
        let workspace = reactor.state.windows.workspace_for_window(window);
        window_server_appeared(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
        // Listing on a user Space while the fullscreen Space still exists is transitional.
        for (complete, returned) in [(false, true), (true, false), (true, true)] {
            reactor.handle_event(space_state_event_with(vec![screen], vec![Some(user)], |s| {
                s.membership_complete = complete;
                s.active_window_spaces.clear();
                if returned {
                    s.active_window_spaces.insert(wsid, user);
                    s.fullscreen_spaces.insert(fullscreen);
                }
            }));
            assert!(reactor.state.windows.is_window_native_fullscreen_suspended(window));
            assert!(!has_window_in_layout(&mut reactor, user, screen, window));
        }
        reactor.handle_event(space_state_event_with(vec![screen], vec![Some(user)], |s| {
            s.membership_complete = true;
            s.active_window_spaces.clear();
            if exit_by_membership {
                s.active_window_spaces.insert(wsid, user);
            } else {
                s.destroyed_spaces.insert(fullscreen);
            }
        }));
        assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_none());
        assert_eq!(reactor.state.windows.workspace_for_window(window), workspace);
        reactor.state.windows.set_window_server_space(wsid, Some(fullscreen));
        reactor.state.windows.mark_window_hidden(wsid);
        window_server_destroyed(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
        assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_none());
        assert!(has_window_in_layout(&mut reactor, user, screen, window));
        let next = SpaceId::new(fullscreen.get() + 10);
        window_server_appeared(&mut reactor, wsid, next, SpaceEventKind::Fullscreen);
        window_server_destroyed(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
        assert_eq!(
            reactor
                .state
                .windows
                .native_fullscreen_record_for_window(window)
                .unwrap()
                .fullscreen_space,
            next
        );
    }
}

#[test]
fn fullscreen_exit_waits_for_ax_identity_without_losing_workspace() {
    let (mut reactor, window, wsid, user, _, screen) = reactor_with_window_on_space1();
    let fullscreen = SpaceId::new(0x400000000 + user.get());
    let workspace = reactor.state.windows.workspace_for_window(window).unwrap();
    let info = reactor.state.windows.window(window).unwrap().info.clone();
    window_server_appeared(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
    reactor.handle_event(Event::WindowDestroyed(window));
    reactor.handle_event(space_state_event_with(vec![screen], vec![Some(user)], |state| {
        state.active_window_spaces.insert(wsid, user);
        state.membership_complete = true;
    }));
    assert_eq!(
        reactor.state.windows.workspace_for_window(window),
        Some(workspace)
    );
    assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_some());
    assert!(!has_window_in_layout(&mut reactor, user, screen, window));
    // A duplicate appearance of the exiting Space cannot roll recovery back
    // while AX admission is still unavailable.
    window_server_appeared(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
    // The surviving WindowServer identity binds a replacement AX identity.
    let replacement = WindowId::new(window.pid, 99);
    reactor.discover_test_windows(window.pid, vec![(replacement, info)], vec![replacement]);
    assert!(reactor.state.windows.native_fullscreen_record_for_window(replacement).is_none());
    assert_eq!(
        reactor.state.windows.workspace_for_window(replacement),
        Some(workspace)
    );
    assert!(has_window_in_layout(&mut reactor, user, screen, replacement));
    assert!(!has_window_in_layout(&mut reactor, user, screen, window));
}

#[test]
fn transfer_exhaustion_preserves_written_geometry_and_accepts_later_membership() {
    let (mut reactor, window, wsid, _, target, _) = reactor_with_window_on_space1();
    let stale = reactor.state.windows.window(window).unwrap().frame_monotonic;
    let written = CGRect::new(CGPoint::new(1300., 200.), CGSize::new(700., 500.));
    reactor.state.windows.window_mut(window).unwrap().frame_monotonic = written;
    reactor.track_test_window_server_info(wsid, window.pid, stale);
    let store = &mut reactor.state.windows;
    store.request_transfer(window, Some(written), target, true);
    let generation = store.record(window).unwrap().pending_transfer().unwrap().generation;
    for revision in [11, 12, 13] {
        store.advance_transfer(window, revision, true);
    }
    assert_eq!(store.record(window).unwrap().frame(), Some(written));
    assert_eq!(
        store.record(window).unwrap().pending_transfer().unwrap().status,
        crate::model::window_store::TransferStatus::Deferred
    );
    assert!(!store.confirm_transfer(window, generation, 14, None));
    assert!(store.confirm_transfer(window, generation, 14, Some(target)));
    assert_eq!(store.record(window).unwrap().frame(), Some(written));
}

#[test]
fn startup_discovers_fullscreen_without_an_entry_notification() {
    let mut reactor = test_reactor();
    let user = SpaceId::new(1);
    let fullscreen = SpaceId::new(0x400000001);
    let window = WindowId::new(61, 1);
    let wsid = WindowServerId::new(610001);
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let frame = CGRect::new(CGPoint::new(50., 50.), CGSize::new(900., 700.));
    reactor.handle_event(space_state_event_with(vec![screen], vec![Some(user)], |state| {
        state.fullscreen_spaces.insert(fullscreen);
    }));
    reactor.add_test_app(window.pid);
    reactor.track_test_window_server_info(wsid, window.pid, frame);
    let info = make_window_info(frame, Some(wsid), "Already Fullscreen", None);
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![fullscreen.get()]));
    reactor.discover_test_windows(window.pid, vec![(window, info.clone())], vec![window]);
    assert!(reactor.state.windows.is_window_native_fullscreen_suspended(window));
    assert!(!has_window_in_layout(&mut reactor, user, screen, window));
    // The membership query can be transitional; a user Space alongside a
    // fullscreen Space in the same response is not an unambiguous return.
    crate::sys::window_server::set_window_spaces_override(
        wsid,
        Some(vec![fullscreen.get(), user.get()]),
    );
    reactor.discover_test_windows(window.pid, vec![(window, info.clone())], vec![window]);
    assert!(reactor.state.windows.is_window_native_fullscreen_suspended(window));
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![user.get()]));
    reactor.discover_test_windows(window.pid, vec![(window, info)], vec![window]);
    assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_none());
    assert!(has_window_in_layout(&mut reactor, user, screen, window));
    crate::sys::window_server::set_window_spaces_override(wsid, None);
}

#[test]
fn fullscreen_space_replacement_during_churn_keeps_geometry_suspended() {
    // A transitional listing on the user Space does not outweigh a live replacement.
    for listed in [false, true] {
        let (mut reactor, window, wsid, user, _, screen) = reactor_with_window_on_space1();
        let old = SpaceId::new(0x400000001);
        let new = SpaceId::new(0x400000002);
        let workspace = reactor.state.windows.workspace_for_window(window);
        window_server_appeared(&mut reactor, wsid, old, SpaceEventKind::Fullscreen);
        crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![new.get()]));
        reactor.handle_event(space_state_event_with(vec![screen], vec![Some(user)], |state| {
            state.fullscreen_spaces.insert(new);
            state.destroyed_spaces.insert(old);
            state.active_window_spaces.clear();
            if listed {
                state.membership_complete = true;
                state.active_window_spaces.insert(wsid, user);
            }
        }));
        let record = reactor.state.windows.native_fullscreen_record_for_window(window).unwrap();
        assert_eq!(record.fullscreen_space, new);
        assert_eq!(reactor.state.windows.workspace_for_window(window), workspace);
        assert!(!has_window_in_layout(&mut reactor, user, screen, window));
        crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![user.get()]));
        window_server_appeared(&mut reactor, wsid, user, SpaceEventKind::User);
        assert!(reactor.state.windows.native_fullscreen_record_for_window(window).is_none());
        assert!(has_window_in_layout(&mut reactor, user, screen, window));
        crate::sys::window_server::set_window_spaces_override(wsid, None);
    }
}

fn two_displays(
    settings: crate::common::config::VirtualWorkspaceSettings,
) -> (Apps, Reactor, SpaceId, SpaceId) {
    let mut reactor = test_reactor_with_workspace_settings(&settings);
    reactor.config.virtual_workspaces = settings;
    let (a, b) = (SpaceId::new(1), SpaceId::new(2));
    reactor.handle_event(space_state_event(vec![shared_left(), shared_right()], vec![
        Some(a),
        Some(b),
    ]));
    let mut apps = Apps::new();
    make_active_app(
        &mut apps,
        &mut reactor,
        1,
        make_windows(1),
        Some(WindowId::new(1, 1)),
    );
    (apps, reactor, a, b)
}

fn shared_settings() -> crate::common::config::VirtualWorkspaceSettings {
    crate::common::config::VirtualWorkspaceSettings {
        mode: crate::common::config::WorkspaceMode::Global,
        default_workspace_count: 4,
        ..Default::default()
    }
}

#[test]
fn native_return_waits_for_a_global_destination_without_losing_eviction() {
    use crate::layout_engine::systems::LayoutSystem;
    use crate::model::virtual_workspace::WorkspaceTransferReason;

    let mut settings = shared_settings();
    settings.default_workspace_count = 6;
    let (mut apps, mut reactor, original, landing_space) = two_displays(settings);
    let window = WindowId::new(1, 1);
    let original_workspaces = reactor.test_workspace_ids(original);
    let remembered = original_workspaces[2];
    assert!(reactor.assign_test_window_to_workspace(original, window, remembered));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(original, window));
    reactor.commit_test(|reactor, changes| {
        reactor.reassign_window_to_authoritative_space(changes, window, landing_space, true)
    });
    let landed = reactor.state.windows.workspace_for_window(window).unwrap();
    let landing_layout = reactor.layout_manager.layout_engine.workspaces()[landed]
        .active_layout()
        .unwrap();
    assert!(
        reactor.layout_manager.layout_engine.workspaces()[landed]
            .layout_system
            .contains_window(landing_layout, window)
    );
    let dormant = SpaceId::new(99);
    for &workspace in &original_workspaces {
        assert!(
            reactor.layout_manager.layout_engine.workspaces_mut().transfer_workspace(
                workspace,
                dormant,
                None,
                WorkspaceTransferReason::Restoration
            )
        );
    }
    apps.requests();
    let snapshot = [(reactor.test_window_server_id(window), Some(original))];
    for _ in 0..3 {
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_windows_in_authoritative_active_snapshot(changes, &snapshot, &[])
        });
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(landed));
        assert!(
            reactor.layout_manager.layout_engine.workspaces()[landed]
                .layout_system
                .contains_window(landing_layout, window)
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.eviction_ordinal(
                &reactor.state.windows,
                window,
                original
            ),
            Some(2)
        );
        assert!(reactor.test_workspace_ids(original).is_empty());
        assert!(reactor.state.windows.record(window).unwrap().pending_transfer().is_none());
        assert!(
            apps.requests().is_empty(),
            "incomplete recovery must not write geometry"
        );
    }
    for &workspace in &original_workspaces {
        assert!(
            reactor.layout_manager.layout_engine.workspaces_mut().transfer_workspace(
                workspace,
                original,
                None,
                WorkspaceTransferReason::Restoration
            )
        );
    }
    assert!(reactor.set_test_active_workspace(original, original_workspaces[0]));
    reactor.commit_test(|reactor, changes| {
        reactor.reconcile_windows_in_authoritative_active_snapshot(changes, &snapshot, &[])
    });
    assert_eq!(
        reactor.state.windows.workspace_for_window(window),
        Some(remembered)
    );
    assert_eq!(
        reactor.layout_manager.layout_engine.take_eviction(window),
        None,
        "successful restoration consumes the record"
    );
}

#[test]
fn native_return_preserves_normal_restoration_and_missing_ordinal_fallback() {
    use crate::common::config::WorkspaceMode;
    use crate::model::virtual_workspace::WorkspaceTransferReason;

    for (mode, missing_ordinal) in [
        (WorkspaceMode::Global, false),
        (WorkspaceMode::PerDisplay, false),
        (WorkspaceMode::Global, true),
    ] {
        let mut settings = shared_settings();
        settings.mode = mode;
        settings.default_workspace_count = 6;
        let (_, mut reactor, original, landing_space) = two_displays(settings);
        let window = WindowId::new(1, 1);
        let workspaces = reactor.test_workspace_ids(original);
        let remembered = workspaces[2];
        assert!(reactor.assign_test_window_to_workspace(original, window, remembered));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(original, window));
        reactor.commit_test(|reactor, changes| {
            reactor.reassign_window_to_authoritative_space(changes, window, landing_space, true)
        });
        assert_eq!(
            reactor.layout_manager.layout_engine.eviction_ordinal(
                &reactor.state.windows,
                window,
                original
            ),
            Some(2)
        );
        if missing_ordinal {
            assert!(
                reactor.layout_manager.layout_engine.workspaces_mut().transfer_workspace(
                    remembered,
                    SpaceId::new(99),
                    None,
                    WorkspaceTransferReason::Restoration
                )
            );
        }
        assert!(reactor.set_test_active_workspace(original, workspaces[0]));
        let snapshot = [(reactor.test_window_server_id(window), Some(original))];
        for _ in 0..2 {
            reactor.commit_test(|reactor, changes| {
                reactor.reconcile_windows_in_authoritative_active_snapshot(changes, &snapshot, &[])
            });
            assert_eq!(
                reactor.state.windows.workspace_for_window(window),
                Some(if missing_ordinal {
                    workspaces[0]
                } else {
                    remembered
                })
            );
            assert_eq!(reactor.layout_manager.layout_engine.take_eviction(window), None);
        }
    }
}

#[test]
fn commands_follow_a_window_move_node_carried_to_another_display() {
    let (mut apps, mut reactor, a, b) = two_displays(Default::default());
    let window = WindowId::new(1, 1);
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Right));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(b));
    reactor.handle_test_layout_command(LayoutCommand::MoveNode(Direction::Left));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(a));
}

#[test]
fn shared_mode_opens_new_windows_on_the_pointer_display() {
    let mut ruled = shared_settings();
    ruled.app_rules = vec![crate::common::config::AppWorkspaceRule {
        app_id: Some("com.testapp1".into()),
        workspace: Some(WorkspaceSelector::Index(1)),
        ..Default::default()
    }];
    for (settings, follows_pointer) in [(shared_settings(), true), (ruled, false)] {
        let (mut apps, mut reactor, a, b) = two_displays(settings);
        let window = WindowId::new(1, 1002);
        let frame = CGRect::new(CGPoint::new(200., 200.), CGSize::new(400., 400.));
        crate::sys::window_server::set_cursor_location_override(Some(CGPoint::new(1500., 500.)));
        reactor.handle_event(Event::WindowCreated(
            window,
            make_window_info(frame, None, "New Window", None),
            None,
            None,
        ));
        apps.simulate_until_quiet(&mut reactor);
        crate::sys::window_server::set_cursor_location_override(None);
        let expected = if follows_pointer { b } else { a };
        assert_eq!(reactor.assigned_space_for_window_id(window), Some(expected));
    }
}

#[test]
fn shared_move_workspace_to_display_moves_a_rule_bound_workspace_and_suspends_the_rule() {
    let mut settings = shared_settings();
    settings.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Index(0),
        layout: None,
        display: Some(vec!["test-display-0".into(), "right".into()]),
    }];
    let (_apps, mut reactor, a, b) = two_displays(settings);
    let pinned = reactor.test_workspace_ids(a)[0];
    for (index, target, overridden) in [(1, b, true), (0, a, false)] {
        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::MoveWorkspaceToDisplay {
                selector: DisplaySelector::Index(index),
                wrap_around: false,
            },
        )));
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_workspace_placements(
                changes,
                &reactor.active_spaces.clone(),
                &reactor.space_state.screens.clone(),
                false,
                None,
                &[],
                &[],
            )
        });
        let workspace = &reactor.layout_manager.layout_engine.workspaces()[pinned];
        assert_eq!(
            (workspace.space, workspace.rule_overridden),
            (target, overridden)
        );
    }
}

#[test]
fn shared_destroyed_dormant_desktop_releases_ownership_without_rebuilding_catalog() {
    let (_, mut reactor, a, b) = two_displays(shared_settings());
    let dormant = reactor.test_workspace_ids(b);
    let next = SpaceId::new(3);
    // Switching desktops preserves the old desktop's ownership while it exists.
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(next)],
        |s| {
            s.display_space_ids.insert("test-display-1".into(), vec![b, next]);
            s.membership_complete = true;
        },
    ));
    assert!(
        dormant
            .iter()
            .all(|&id| reactor.layout_manager.layout_engine.workspaces()[id].space == b)
    );
    let catalog: Vec<_> = reactor.layout_manager.layout_engine.workspaces().catalog().collect();
    // Deleting that inactive desktop does not change either visible desktop.
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(next)],
        |s| {
            s.destroyed_spaces.insert(b);
            s.should_force_refresh_layout = true;
            s.membership_complete = true;
        },
    ));
    let store = reactor.layout_manager.layout_engine.workspaces();
    assert!(dormant.iter().all(|&id| store[id].space == next));
    assert_eq!(store.catalog().collect::<Vec<_>>(), catalog);
}

#[test]
fn shared_explicit_move_overrides_an_unavailable_pin_across_reload_and_return() {
    let mut settings = shared_settings();
    settings.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Index(0),
        layout: None,
        display: Some(vec!["offline-pin".into()]),
    }];
    let (_, mut reactor, a, b) = two_displays(settings);
    let id = reactor.test_workspace_ids(a)[0];
    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::MoveWorkspaceToDisplay {
            selector: DisplaySelector::Index(1),
            wrap_around: false,
        },
    )));
    reactor.handle_event(Event::ConfigUpdated(reactor.config.clone()));
    let mut snapshot =
        forwarded_space_state(make_screen_snapshots(vec![shared_left(), shared_right()], vec![
            Some(a),
            Some(b),
        ]));
    snapshot.screens[0].display_uuid = "offline-pin".into();
    snapshot.display_space_ids.remove("test-display-0");
    snapshot.display_space_ids.insert("offline-pin".into(), vec![a]);
    snapshot.display_set_changed = true;
    snapshot.membership_complete = true;
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    let workspace = &reactor.layout_manager.layout_engine.workspaces()[id];
    assert_eq!(
        workspace.space, b,
        "reconnecting a pin must preserve the explicit destination"
    );
    assert!(workspace.rule_overridden);

    let pin = reactor.config.virtual_workspaces.workspace_rules[0].clone();
    let layout = crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Name(workspace.name.clone()),
        layout: Some(LayoutMode::Stack),
        display: None,
    };
    // Layout-only rules and reordering leave the effective pin unchanged.
    // Removing it keeps ownership; adding it back explicitly reactivates it.
    for (rules, target, overridden) in [
        (vec![pin.clone(), layout.clone()], b, true),
        (vec![layout.clone(), pin.clone()], b, true),
        (vec![layout.clone()], b, true),
        (vec![layout, pin], a, false),
    ] {
        let mut config = reactor.config.clone();
        config.virtual_workspaces.workspace_rules = rules;
        reactor.handle_event(Event::ConfigUpdated(config));
        let workspace = &reactor.layout_manager.layout_engine.workspaces()[id];
        assert_eq!(
            (workspace.space, workspace.rule_overridden),
            (target, overridden)
        );
        assert_eq!(workspace.layout_mode(), LayoutMode::Stack);
    }
    // A changed ordered rule explicitly reactivates automatic placement.
    let mut config = reactor.config.clone();
    config.virtual_workspaces.workspace_rules.last_mut().unwrap().display =
        Some(vec!["test-display-1".into(), "offline-pin".into()]);
    reactor.handle_event(Event::ConfigUpdated(config));
    let workspace = &reactor.layout_manager.layout_engine.workspaces()[id];
    assert_eq!((workspace.space, workspace.rule_overridden), (b, false));
}

#[test]
fn connecting_displays_balances_the_existing_global_catalog() {
    let spaces = [1, 2, 3].map(SpaceId::new);
    let frames =
        [0., 1000., 2000.].map(|x| CGRect::new(CGPoint::new(x, 0.), CGSize::new(1000., 900.)));
    let topology = |count| {
        space_state_event_with(
            frames[..count].to_vec(),
            spaces[..count].iter().copied().map(Some).collect(),
            |snapshot| {
                snapshot.display_set_changed = true;
                snapshot.membership_complete = true;
                snapshot.resized_spaces = spaces[..count]
                    .iter()
                    .zip(&frames)
                    .map(|(&space, frame)| (space, frame.size))
                    .collect();
            },
        )
    };
    for (display_rules, app_rules) in [(false, false), (false, true), (true, true)] {
        let mut settings = shared_settings();
        settings.default_workspace_count = 6;
        if display_rules {
            settings.workspace_rules = [0, 1, 0]
                .into_iter()
                .enumerate()
                .map(|(index, display)| crate::common::config::WorkspaceLayoutRule {
                    workspace: WorkspaceSelector::Index(index),
                    layout: None,
                    display: Some(vec![format!("test-display-{display}")]),
                })
                .collect();
        }
        if app_rules {
            settings.app_rules = vec![crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                workspace: Some(WorkspaceSelector::Index(5)),
                ..Default::default()
            }];
        }
        let mut reactor = test_reactor_with_workspace_settings(&settings);
        reactor.config.virtual_workspaces = settings;
        reactor.handle_event(topology(1));
        let original = reactor.test_workspace_ids(spaces[0]);
        let mut apps = Apps::new();
        let window = WindowId::new(1, 1);
        make_active_app(&mut apps, &mut reactor, 1, make_windows(1), None);
        let workspace = original[if app_rules { 5 } else { 0 }];
        assert_eq!(
            reactor.state.windows.workspace_for_window(window),
            Some(workspace)
        );

        let mut manual = None;
        for count in [2, 2, 3, 3] {
            let before: Vec<_> = {
                let store = reactor.layout_manager.layout_engine.workspaces();
                original.iter().map(|&id| store[id].space).collect()
            };
            reactor.handle_event(topology(count));
            apps.simulate_until_quiet(&mut reactor);
            let store = reactor.layout_manager.layout_engine.workspaces();
            assert_eq!(store.catalog().collect::<Vec<_>>(), original);
            for (index, expected) in original.chunks_exact(6 / count).enumerate() {
                let actual = store.workspace_ids(spaces[index]);
                assert_eq!(actual.len(), expected.len());
            }
            let moved: Vec<_> = original
                .iter()
                .zip(before)
                .filter(|(id, old)| store[**id].space != *old)
                .collect();
            assert!(moved.iter().all(|(id, _)| store[**id].space == spaces[count - 1]
                || (display_rules && **id == original[1] && count == 2)));
            if display_rules {
                for (index, owner) in [0, 1, 0].into_iter().enumerate() {
                    assert_eq!(store[original[index]].space, spaces[owner]);
                }
            }
            assert_eq!(
                reactor.state.windows.workspace_for_window(window),
                Some(workspace)
            );
            assert_eq!(
                reactor.assigned_space_for_window_id(window),
                Some(store[workspace].space)
            );
            if let Some(id) = manual {
                assert_eq!(store[id].space, spaces[1]);
            } else if display_rules && count == 2 {
                let id = *store.workspace_ids(spaces[1]).last().unwrap();
                let store = reactor.layout_manager.layout_engine.workspaces_mut();
                store.transfer_workspace(
                    id,
                    spaces[1],
                    Some("test-display-1"),
                    crate::model::virtual_workspace::WorkspaceTransferReason::Explicit,
                );
                manual = Some(id);
            }
        }
        let owners = {
            let store = reactor.layout_manager.layout_engine.workspaces();
            original.iter().map(|&id| store[id].space).collect::<Vec<_>>()
        };
        for count in [2, 3, 3] {
            reactor.handle_event(topology(count));
            apps.simulate_until_quiet(&mut reactor);
            let store = reactor.layout_manager.layout_engine.workspaces();
            assert_eq!(store.catalog().count(), original.len());
            if count == 3 {
                assert!(original.iter().zip(&owners).all(|(&id, &owner)| store[id].space == owner));
            }
        }
    }
}

#[test]
fn display_rules_balance_an_existing_eight_to_two_split() {
    use crate::common::config::WorkspaceLayoutRule;

    let (lg, other) = (SpaceId::new(1), SpaceId::new(2));
    let mut screens =
        make_screen_snapshots(vec![shared_left(), shared_right()], vec![Some(lg), Some(other)]);
    screens[0].name = Some("LG UltraFine".into());
    let topology = || Event::SpaceStateChanged(forwarded_space_state(screens.clone()));
    let names = ["B", "C", "E", "T", "X", "S", "M", "N", "G", "V"];
    let pinned = |workspace, display: &str| WorkspaceLayoutRule {
        workspace,
        layout: None,
        display: Some(vec![display.into()]),
    };
    let mut initial = shared_settings();
    initial.default_workspace_count = names.len();
    initial.workspace_names = names.map(str::to_owned).to_vec();
    let desired = vec![
        pinned(WorkspaceSelector::Name("N".into()), "LG UltraFine"),
        pinned(WorkspaceSelector::Index(0), &screens[0].display_uuid),
        pinned(WorkspaceSelector::Index(5), &screens[1].display_uuid),
        pinned(WorkspaceSelector::Index(1), &screens[1].display_uuid),
    ];
    initial.workspace_rules = desired.clone();
    initial.workspace_rules.extend(
        [2, 3, 4, 6, 8, 9]
            .map(|index| pinned(WorkspaceSelector::Index(index), &screens[0].display_uuid)),
    );
    for restart in [false, true] {
        let mut reactor = test_reactor_with_workspace_settings(&initial);
        reactor.config.virtual_workspaces = initial.clone();
        reactor.handle_event(topology());
        let engine = &reactor.layout_manager.layout_engine;
        assert_eq!(engine.workspaces().workspace_ids(lg).len(), 8);
        let original: Vec<_> = engine.workspaces().catalog().collect();
        let mut config = reactor.config.clone();
        config.virtual_workspaces.workspace_rules = desired.clone();
        if restart {
            let saved = engine.serialize_to_string(&reactor.state.windows);
            reactor = test_reactor_with_workspace_settings(&config.virtual_workspaces);
            reactor.layout_manager.layout_engine =
                LayoutEngine::deserialize_from_str(&saved).unwrap();
        }
        reactor.handle_event(Event::ConfigUpdated(config));
        reactor.handle_event(topology());
        let store = reactor.layout_manager.layout_engine.workspaces();
        assert_eq!(store.catalog().collect::<Vec<_>>(), original);
        assert_eq!(store.workspace_ids(lg).len(), 5, "restart: {restart}");
        assert_eq!(store.workspace_ids(other).len(), 5);
        for (index, owner) in [(0, lg), (1, other), (5, other), (7, lg)] {
            assert_eq!(store[original[index]].space, owner);
        }
    }
}

#[test]
fn connecting_display_applies_named_pin_after_disambiguating_native_workspaces() {
    let mut settings = shared_settings();
    settings.default_workspace_count = 1;
    settings.workspace_names = vec!["Code".into()];
    settings.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
        workspace: WorkspaceSelector::Name("Code".into()),
        layout: None,
        display: Some(vec!["test-display-1".into()]),
    }];
    let mut reactor = test_reactor_with_workspace_settings(&settings);
    reactor.config.virtual_workspaces = settings;
    let (a, b, external) = (SpaceId::new(1), SpaceId::new(2), SpaceId::new(3));
    let single = |space| {
        space_state_event_with(vec![shared_left()], vec![Some(space)], |state| {
            state.display_space_ids.insert("test-display-0".into(), vec![a, b]);
        })
    };
    reactor.handle_event(single(a));
    let original = reactor.test_workspace_ids(a)[0];
    reactor.handle_event(single(b));
    let independent = reactor.test_workspace_ids(b)[0];
    reactor.handle_event(single(a));
    assert_eq!(
        reactor.layout_manager.layout_engine.workspaces()[independent].name,
        "Code"
    );
    let connect = || {
        space_state_event_with(
            vec![shared_left(), shared_right()],
            vec![Some(a), Some(external)],
            |state| {
                state.display_space_ids.insert("test-display-0".into(), vec![a, b]);
            },
        )
    };
    // A duplicate snapshot must not move the now-disambiguated workspace later.
    for _ in 0..2 {
        reactor.handle_event(connect());
        let workspaces = reactor.layout_manager.layout_engine.workspaces();
        assert_eq!(
            workspaces[independent].space, b,
            "the other native Space stays isolated"
        );
        assert_eq!(
            workspaces[original].space, external,
            "the named pin still applies"
        );
        assert_ne!(workspaces[independent].name, workspaces[original].name);
        assert_eq!(
            workspaces.catalog().count(),
            2,
            "applying the pin preserves both existing identities"
        );
        assert_eq!(workspaces.active_workspace(a), None);
    }
}

#[test]
fn named_pin_reload_moves_immediately_without_creating_workspaces() {
    for create_scratch in [false, true] {
        let mut settings = shared_settings();
        settings.default_workspace_count = 2;
        settings.workspace_names = vec!["a".into(), "d".into()];
        settings.workspace_rules = vec![crate::common::config::WorkspaceLayoutRule {
            workspace: WorkspaceSelector::Name("d".into()),
            layout: Some(LayoutMode::Bsp),
            display: Some(vec!["test-display-1".into()]),
        }];
        let (mut apps, mut reactor, a, b) = two_displays(settings);
        let window = WindowId::new(1, 1);
        reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
            workspace: WorkspaceSelector::Name("d".into()),
            follow: false,
            window_id: Some(1),
        });
        apps.simulate_until_quiet(&mut reactor);
        let ids: Vec<_> = reactor.layout_manager.layout_engine.workspaces().catalog().collect();
        assert_eq!(reactor.state.windows.workspace_for_window(window), Some(ids[1]));
        for (display, target) in [("test-display-0", a), ("test-display-1", b)] {
            let mut config = reactor.config.clone();
            config.virtual_workspaces.workspace_rules[0].display = Some(vec![display.into()]);
            reactor.handle_event(Event::ConfigUpdated(config));
            let screen = if target == a {
                shared_left()
            } else {
                shared_right()
            };
            assert!(
                reactor
                    .state
                    .windows
                    .record(window)
                    .and_then(|record| record.pending_transfer())
                    .and_then(|transfer| transfer.requested_frame)
                    .is_some_and(|frame| screen.contains(frame.mid())),
                "reloading a named pin must place the window before selecting its workspace"
            );
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces()[ids[1]].space,
                target
            );
            // Repeated exposure must retain the workspace moved to balance the displays.
            reactor.handle_event(space_state_event_with(
                vec![shared_left(), shared_right()],
                vec![Some(a), Some(b)],
                |s| s.should_force_refresh_layout = true,
            ));
            if target == a {
                let workspaces = reactor.layout_manager.layout_engine.workspaces_mut();
                assert_eq!(workspaces.active_workspace(b), Some(ids[0]));
                if create_scratch {
                    workspaces.create_workspace(b, Some("scratch".into())).unwrap();
                }
                let snapshot = reactor
                    .layout_manager
                    .layout_engine
                    .serialize_to_string(&reactor.state.windows)
                    .replace(
                        "rule_overridden:false",
                        "rule_overridden:false,display_fallback:true",
                    );
                reactor.layout_manager.layout_engine =
                    LayoutEngine::deserialize_from_str(&snapshot).unwrap();
                reactor.handle_event(Event::ConfigUpdated(reactor.config.clone()));
            }
        }
        let catalog: Vec<_> = reactor.layout_manager.layout_engine.workspaces().catalog().collect();
        assert_eq!(&catalog[..ids.len()], &ids);
        assert_eq!(catalog.len(), ids.len() + usize::from(create_scratch));
    }
}

#[test]
fn floating_frames_follow_same_desktop_display_geometry_through_undock_and_redock() {
    for (mode, width, fitted_width) in [
        (LayoutMode::Bsp, 350., 350.),
        (LayoutMode::Floating, 950., 700.),
    ] {
        let (mut apps, mut reactor, a, b) = two_displays(shared_settings());
        let window = WindowId::new(1, 1);
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode,
        });
        if mode != LayoutMode::Floating {
            reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        }
        apps.simulate_until_quiet(&mut reactor);
        let workspace = reactor.state.windows.workspace_for_window(window).unwrap();
        let original = CGRect::new(
            CGPoint::new(if width == 350. { 600. } else { 50. }, 120.),
            CGSize::new(width, 400.),
        );
        reactor.layout_manager.layout_engine.prepare_window_placement(
            &mut reactor.state.windows,
            window,
            original,
        );
        apps.windows.get_mut(&window).unwrap().frame = original;
        // The surviving native desktop shrinks without a workspace transfer.
        let laptop = CGRect::new(CGPoint::new(0., 0.), CGSize::new(700., 600.));
        for frame in [laptop, shared_left(), laptop, shared_left()] {
            reactor.handle_event(space_state_event_with(vec![], vec![], |s| {
                s.display_set_changed = true;
                s.membership_complete = true;
            }));
            let (frames, spaces) = if frame == laptop {
                (vec![frame], vec![Some(a)])
            } else {
                (vec![frame, shared_right()], vec![Some(a), Some(b)])
            };
            reactor.handle_event(space_state_event_with(frames, spaces, |s| {
                s.display_set_changed = true;
                s.should_force_refresh_layout = true;
                s.membership_complete = true;
                s.active_window_spaces.insert(WindowServerId::new(10_001), a);
            }));
            apps.simulate_until_quiet(&mut reactor);
            let actual = reactor
                .layout_manager
                .layout_engine
                .get_floating_position(workspace, window)
                .unwrap();
            assert!(
                actual.min().x >= frame.min().x && actual.max().x <= frame.max().x,
                "{mode:?}: {actual:?}"
            );
            assert!(actual.min().y >= frame.min().y && actual.max().y <= frame.max().y);
            assert_eq!(
                actual.size,
                CGSize::new(if frame == laptop { fitted_width } else { width }, 400.)
            );
            if mode == LayoutMode::Bsp {
                assert_eq!(actual.origin.x, if frame == laptop { 350. } else { 600. });
            }
        }
    }
}

#[test]
fn floating_display_transfer_round_trip_preserves_user_geometry() {
    for (mode, single_window) in [
        (LayoutMode::Bsp, false),
        (LayoutMode::Bsp, true),
        (LayoutMode::Floating, false),
    ] {
        let (mut apps, mut reactor, _, _) = two_displays(shared_settings());
        let window = WindowId::new(1, 1);
        let frame_changed = |frame, requested| {
            Event::WindowFrameChanged(
                window,
                frame,
                None,
                Requested(requested),
                Some(MouseState::Up),
            )
        };
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode,
        });
        if mode != LayoutMode::Floating {
            reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        }
        let move_to = |index| {
            Event::Command(Command::Reactor(if single_window {
                ReactorCommand::MoveWindowToDisplay {
                    selector: DisplaySelector::Index(index),
                    window_id: Some(1),
                }
            } else {
                ReactorCommand::MoveWorkspaceToDisplay {
                    selector: DisplaySelector::Index(index),
                    wrap_around: false,
                }
            }))
        };
        reactor.handle_event(move_to(1));
        apps.simulate_until_quiet(&mut reactor);
        reactor.state.windows.window_mut(window).unwrap().info.min_size =
            Some(CGSize::new(1100., 450.));
        let mut original = CGRect::new(CGPoint::new(1050., 123.), CGSize::new(1400., 500.));
        apps.windows.get_mut(&window).unwrap().frame = original;
        reactor.handle_event(frame_changed(original, false));
        for target in [0, 1, 0, 1] {
            reactor.handle_event(move_to(target));
            apps.simulate_until_quiet(&mut reactor);
            let frame = reactor
                .layout_manager
                .layout_engine
                .get_floating_position(
                    reactor.state.windows.workspace_for_window(window).unwrap(),
                    window,
                )
                .unwrap();
            assert_eq!(
                frame.size.width,
                if target == 0 {
                    1100.
                } else {
                    original.size.width
                }
            );
            if target == 1 {
                assert_eq!(frame, original);
                original.size = CGSize::new(1200., 470.);
                apps.windows.get_mut(&window).unwrap().frame = original;
                reactor.handle_event(frame_changed(original, false));
            } else {
                // Native acknowledgements may quantize our fractional projection.
                apps.windows.get_mut(&window).unwrap().frame = frame.round();
                reactor.handle_event(frame_changed(frame.round(), true));
            }
        }
        reactor.handle_event(move_to(0));
        apps.simulate_until_quiet(&mut reactor);
        let projected = reactor.state.windows.window(window).unwrap().frame_monotonic.round();
        // AX may acknowledge an adjusted frame. A later user move back to the
        // rounded projection is still new intent, even though it matches an old write.
        let mut adjusted = projected;
        adjusted.origin.y += 10.;
        reactor.handle_event(frame_changed(adjusted, true));
        apps.windows.get_mut(&window).unwrap().frame = projected;
        reactor.handle_event(frame_changed(projected, false));
        reactor.handle_event(move_to(1));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(apps.windows[&window].frame.size, projected.size);
    }
}

#[test]
fn window_moves_never_relocate_workspaces_or_strand_layout_members() {
    let (a, b) = (SpaceId::new(1), SpaceId::new(2));
    let windows = [1, 2, 3].map(|idx| WindowId::new(1, idx));
    use crate::common::config::MAX_WORKSPACES;

    for (count, at_capacity) in [(1, false), (2, false), (1, true)] {
        let mut settings = shared_settings();
        settings.default_workspace_count = count;
        let mut reactor = test_reactor_with_workspace_settings(&settings);
        reactor.config.virtual_workspaces = settings;
        reactor.handle_event(space_state_event(vec![shared_left()], vec![Some(a)]));
        let mut apps = Apps::new();
        make_active_app(&mut apps, &mut reactor, 1, make_windows(3), Some(windows[0]));
        reactor.handle_event(space_state_event(vec![shared_left(), shared_right()], vec![
            Some(a),
            Some(b),
        ]));
        let model = |r: &Reactor| {
            let store = r.layout_manager.layout_engine.workspaces();
            let owners: Vec<_> = store.catalog().map(|id| (id, store[id].space)).collect();
            (owners, windows.map(|w| r.state.windows.workspace_for_window(w)))
        };
        if at_capacity {
            let store = reactor.layout_manager.layout_engine.workspaces_mut();
            for _ in 1..MAX_WORKSPACES {
                store.create_workspace(a, None).unwrap();
            }
        }
        let before = model(&reactor);
        assert_eq!(
            before.0.iter().filter(|&&(_, owner)| owner == b).count(),
            count - 1,
            "display discovery must preserve the configured catalog"
        );
        let move_first = |index| {
            Event::Command(Command::Reactor(ReactorCommand::MoveWindowToDisplay {
                selector: DisplaySelector::Index(index),
                window_id: Some(1),
            }))
        };
        for _ in 0..2 {
            reactor.handle_event(move_first(1));
            apps.simulate_until_quiet(&mut reactor);
        }
        let Some(target) = reactor.layout_manager.layout_engine.workspaces().active_workspace(b)
        else {
            assert!(at_capacity);
            assert_eq!(model(&reactor), before);
            assert!(reactor.state.windows.record(windows[0]).unwrap().pending_transfer().is_none());
            for window in windows {
                assert!(has_window_in_layout(&mut reactor, a, shared_left(), window));
            }
            continue;
        };
        assert!(!at_capacity);
        // A newly connected display with a workspace accepts commands and pointer placement.
        let opened = WindowId::new(1, 9);
        crate::sys::window_server::set_cursor_location_override(Some(CGPoint::new(1500., 500.)));
        reactor.handle_event(Event::WindowCreated(
            opened,
            make_window_info(shared_left(), None, "New Window", None),
            None,
            None,
        ));
        apps.simulate_until_quiet(&mut reactor);
        crate::sys::window_server::set_cursor_location_override(None);
        assert_eq!(reactor.assigned_space_for_window_id(opened), Some(b));
        let wsids = windows.map(|w| reactor.test_window_server_id(w));
        reactor.handle_event(space_state_event_with(
            vec![shared_left(), shared_right()],
            vec![Some(a), Some(b)],
            |s| {
                s.membership_complete = true;
                s.active_window_spaces.extend([(wsids[0], b), (wsids[1], a), (wsids[2], a)]);
            },
        ));
        apps.simulate_until_quiet(&mut reactor);
        let (owners, members) = model(&reactor);
        assert_eq!(&owners[..before.0.len()], &before.0);
        assert_eq!(owners.len(), before.0.len() + usize::from(count == 1));
        if count == 1 {
            assert_eq!(owners.last(), Some(&(target, b)));
        }
        assert_eq!(members, [Some(target), before.1[1], before.1[2]]);
        assert!(has_window_in_layout(&mut reactor, b, shared_right(), windows[0]));
        assert!(!has_window_in_layout(&mut reactor, a, shared_left(), windows[0]));
        for window in &windows[1..] {
            assert!(has_window_in_layout(&mut reactor, a, shared_left(), *window));
            assert!(shared_left().contains(apps.windows[window].frame.mid()));
        }
        assert!(shared_right().contains(apps.windows[&windows[0]].frame.mid()));
    }
}

#[test]
fn deminiaturized_window_restores_exact_layout_including_restart() {
    for mode in [
        LayoutMode::Traditional,
        LayoutMode::Bsp,
        LayoutMode::Stack,
        LayoutMode::MasterStack,
        LayoutMode::Scrolling,
    ] {
        for (stale_snapshot, native_metadata, native_event_first) in [
            (false, false, true),
            (true, false, true),
            (true, true, true),
            (false, false, false),
        ] {
            let mut apps = Apps::new();
            let mut reactor = test_reactor();
            let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
            let space = SpaceId::new(1);
            reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            apps.make_app_and_settle(&mut reactor, 1, make_windows(3));
            let original = test_layout(&mut reactor, space, screen);
            let native_frames: Vec<_> =
                original.iter().map(|(wid, _)| (*wid, apps.windows[wid].frame)).collect();
            let restored = WindowId::new(1, 2);
            let owner = reactor.state.windows.workspace_for_window(restored).unwrap();
            if native_event_first {
                reactor.handle_event(Event::WindowServerHidden(
                    reactor.test_window_server_id(restored),
                ));
            }
            reactor.reconcile_test_membership(space, &[WindowId::new(1, 1), WindowId::new(1, 3)]);
            assert_eq!(
                reactor.state.windows.workspace_for_window(restored),
                Some(owner),
                "native hide preceding AX minimize must preserve the workspace"
            );
            assert!(!reactor.state.windows.is_temporarily_unavailable(restored));
            assert_eq!(test_layout(&mut reactor, space, screen), original);
            if stale_snapshot && native_metadata {
                let wsid = reactor.test_window_server_id(restored);
                let mut info = reactor.state.windows.get_window_server_info(wsid).unwrap();
                info.frame = apps.windows[&restored].frame;
                info.layer = 1;
                reactor.commit_test(|reactor, changes| {
                    reactor.update_partial_window_server_info(changes, vec![info])
                });
                assert_eq!(
                    reactor.state.windows.workspace_for_window(restored),
                    Some(owner),
                    "transitional native metadata while hidden must retain the workspace"
                );
                info.layer = 0;
                reactor.commit_test(|reactor, changes| {
                    reactor.update_partial_window_server_info(changes, vec![info])
                });
            } else if stale_snapshot {
                let mut transitional = reactor.state.windows.window(restored).unwrap().info.clone();
                transitional.is_standard = false;
                transitional.frame = apps.windows[&restored].frame;
                reactor.commit_test(|reactor, changes| {
                    reactor.on_windows_discovered_with_app_info(
                        changes,
                        restored.pid,
                        vec![(restored, transitional)],
                        vec![WindowId::new(1, 1), WindowId::new(1, 3)],
                        None,
                    )
                });
                assert_eq!(
                    reactor.state.windows.workspace_for_window(restored),
                    Some(owner),
                    "transitional AX metadata while hidden must retain the workspace"
                );
                reactor.state.windows.window_mut(restored).unwrap().info.is_standard = true;
            }
            reactor.handle_event(Event::WindowMinimized(restored));
            apps.simulate_until_quiet(&mut reactor);
            if stale_snapshot {
                let snapshot = reactor
                    .layout_manager
                    .layout_engine
                    .serialize_to_string(&reactor.state.windows);
                reactor.layout_manager.layout_engine =
                    LayoutEngine::deserialize_from_str(&snapshot).unwrap();
                reactor
                    .layout_manager
                    .layout_engine
                    .set_layout_settings(&reactor.config.settings.layout);
                let ids: Vec<_> = (1..=3).map(|idx| WindowId::new(1, idx)).collect();
                let discovered = ids
                    .iter()
                    .map(|&wid| {
                        let mut info = reactor.state.windows.window(wid).unwrap().info.clone();
                        info.frame = apps.windows[&wid].frame;
                        (wid, info)
                    })
                    .collect();
                for &wid in &ids {
                    reactor.state.windows.remove_window_assignment(wid);
                }
                reactor.commit_test(|reactor, changes| {
                    reactor.on_windows_discovered_with_app_info(changes, 1, discovered, ids, None)
                });
                apps.simulate_until_quiet(&mut reactor);
                assert!(reactor.state.windows.workspace_for_window(restored).is_some());
                assert!(!has_window_in_layout(&mut reactor, space, screen, restored));
            }
            let original_workspace = reactor.state.windows.workspace_for_window(restored).unwrap();
            reactor.reconcile_test_membership(space, &[WindowId::new(1, 1), WindowId::new(1, 3)]);
            assert_eq!(
                reactor.state.windows.workspace_for_window(restored),
                Some(original_workspace)
            );
            reactor.handle_test_workspace_command(space, &LayoutCommand::CreateWorkspace);
            reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
            apps.simulate_until_quiet(&mut reactor);
            let active_workspace =
                reactor.layout_manager.layout_engine.workspaces().active_workspace(space);
            let mut fresh = reactor.state.windows.window(restored).unwrap().info.clone();
            fresh.is_minimized = false;
            if stale_snapshot {
                // Some apps expose a nonstandard AX snapshot while minimized.
                reactor.state.windows.window_mut(restored).unwrap().info.is_standard = false;
            }

            reactor.handle_event(Event::WindowDeminiaturized(restored));
            apps.simulate_until_quiet(&mut reactor);
            // The requested inventory refresh returns the restored snapshot.
            reactor.commit_test(|reactor, changes| {
                reactor.on_windows_discovered_with_app_info(
                    changes,
                    restored.pid,
                    vec![(restored, fresh)],
                    (1..=3).map(|idx| WindowId::new(1, idx)).collect(),
                    None,
                )
            });
            apps.simulate_until_quiet(&mut reactor);
            // Restoring placement and Rift's quiet activations do not select the
            // workspace. Explicit user activation is covered separately.
            reactor.handle_event(Event::ApplicationMainWindowChanged(
                1,
                Some(restored),
                Quiet::Yes,
            ));
            reactor.handle_event(Event::ApplicationActivated(1, Quiet::Yes));
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(
                reactor.layout_manager.layout_engine.workspaces().active_workspace(space),
                active_workspace,
                "restoring an inactive window must not follow a quiet activation"
            );
            assert!(!has_window_in_layout(&mut reactor, space, screen, restored));
            assert!(
                !screen.contains(apps.windows[&restored].frame.mid()),
                "the restored window must remain parked outside the active workspace: {mode:?}, stale={stale_snapshot}, native={native_metadata}, frame={:?}",
                apps.windows[&restored].frame
            );

            assert_eq!(
                reactor.state.windows.workspace_for_window(restored),
                Some(original_workspace),
                "restore must retain the workspace where the window was minimized"
            );
            reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
            apps.simulate_until_quiet(&mut reactor);
            let layout = test_layout(&mut reactor, space, screen);
            assert_eq!(layout, original, "{mode:?} stale={stale_snapshot}");
            for (wid, frame) in native_frames {
                assert!(
                    apps.windows[&wid].frame.same_as(frame),
                    "{mode:?} stale={stale_snapshot} {wid:?}"
                );
            }
        }
    }
}

#[test]
fn restored_window_can_be_explicitly_moved_into_the_active_workspace() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let window = WindowId::new(1, 1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    reactor.handle_event(Event::WindowMinimized(window));
    reactor.handle_test_workspace_command(space, &LayoutCommand::CreateWorkspace);
    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
    reactor.handle_event(Event::WindowDeminiaturized(window));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
        workspace: WorkspaceSelector::Index(1),
        follow: false,
        window_id: Some(1),
    });
    apps.simulate_until_quiet(&mut reactor);
    assert!(has_window_in_layout(&mut reactor, space, screen, window));
    assert!(screen.contains(apps.windows[&window].frame.mid()));
}

#[test]
fn overview_activation_arranges_and_focuses_under_cover() {
    for switch_workspace in [false, true] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let target = WindowId::new(1, 3);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
        let mut config = reactor.config.clone();
        config.settings.layout.scrolling.column_width_ratio = 1.;
        config.settings.layout.scrolling.preserve_window_sizes = false;
        reactor
            .layout_manager
            .layout_engine
            .set_layout_settings(&config.settings.layout);
        reactor.config = config;
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Scrolling,
        });
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, WindowId::new(1, 1)));
        reactor.arrange_test(false, Some(space));
        apps.simulate_until_quiet(&mut reactor);
        if switch_workspace {
            reactor.handle_test_layout_command(LayoutCommand::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(1),
                follow: false,
                window_id: Some(3),
            });
            apps.simulate_until_quiet(&mut reactor);
        }
        let workspace = reactor.test_workspace_ids(space)[usize::from(switch_workspace)];
        apps.requests();
        // Deliberately leave the ordinary presenter busy. A covered handoff must
        // dispatch the final native placements without waiting for its next tick.
        let (animation_tx, animation_rx) = super::animation::AnimationSender::channel();
        reactor.animation_tx = Some(animation_tx);
        let (wm_tx, mut wm_rx) = actor::channel();
        reactor.communication_manager.wm_sender = Some(wm_tx);
        let stamp = Instant::now();
        let display = reactor.space_state.screen_by_space(space).unwrap().display_uuid.clone();
        let (raise_tx, mut raise_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_tx;
        reactor.state.windows.mark_window_hidden(reactor.test_window_server_id(target));
        reactor.handle_event(Event::OverviewSelectWorkspace {
            display: display.clone(),
            workspace,
            window: Some(target),
            transition: Some(stamp),
        });
        let requests = apps.requests();
        assert!(requests.iter().any(|request| matches!(request,
        Request::SetWindowFrames(frames, _, _, _, _) if frames.iter().any(|(id, _)| *id == target)
    )), "workspace must be placed behind the overview, not left on the presentation queue: {requests:?}");
        assert!(
            animation_rx.commands.try_iter().all(|message| !matches!(
                message,
                super::animation::Message::Camera(_)
                    | super::animation::Message::Replace(_)
                    | super::animation::Message::SkipToEnd(_)
            )),
            "the overview must own the only visible transition"
        );
        let prepared = std::iter::from_fn(|| wm_rx.try_recv().ok())
            .find_map(|(_, e)| match e {
                WmEvent::OverviewActivationTarget(target) => Some(target),
                _ => None,
            })
            .expect("workspace preparation must reply before revealing native windows");
        assert_eq!(
            (prepared.workspace, prepared.window, prepared.stamp),
            (workspace, Some(target), stamp)
        );
        assert_eq!(prepared.frames.len(), if switch_workspace { 1 } else { 3 });
        let request = next_raise(&mut raise_rx);
        assert_eq!(
            request.focus_window.map(|(window, _)| window),
            Some(target),
            "stale native visibility must not replace the explicitly selected window"
        );
        animation_rx.commands.try_iter().for_each(drop);
        reactor.handle_event(Event::RaiseCompleted {
            window_id: target,
            sequence_id: 42,
        });
        assert!(reactor.overview_focus.is_none());
        assert!(
            animation_rx.commands.try_iter().all(|message| !matches!(
                message,
                super::animation::Message::Camera(_) | super::animation::Message::Replace(_)
            )),
            "late focus completion must place the final viewport without another scroll"
        );
        let (reply, mut snapshots) = actor::channel();
        reactor.handle_loop_event(Event::Query(query::QueryRequest::Overview {
            shared: true,
            generation: 7,
            moved: Some(target),
            reply,
        }));
        let (
            _,
            crate::actor::mission_control::Event::Snapshot {
                generation, moved, workspaces, ..
            },
        ) = snapshots.try_recv().unwrap()
        else {
            panic!("overview metadata must arrive through its asynchronous reply");
        };
        assert_eq!((generation, moved), (7, Some(target)));
        let frame = workspaces
            .iter()
            .flat_map(|ws| &ws.windows)
            .find(|w| w.id == target)
            .map(|w| w.layout_frame.unwrap_or(w.info.frame))
            .expect("overview must know the final frame before asynchronous native focus");
        assert!(
            frame.min().x >= screen.min().x && frame.max().x <= screen.max().x,
            "activation target is still in the old scrolling viewport: {frame:?}"
        );
        assert!(
            prepared.frames.iter().any(|&(id, f)| id == target && f.same_as(frame)),
            "prepared native placement and overview destination must agree"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(target)
        );
        // Empty workspaces require the same preparation acknowledgement, even
        // though no selected window can provide one.
        let empty = reactor.test_workspace_ids(space)[2];
        reactor.handle_event(Event::OverviewSelectWorkspace {
            display,
            workspace: empty,
            window: None,
            transition: Some(stamp),
        });
        let empty_target = std::iter::from_fn(|| wm_rx.try_recv().ok())
            .find_map(|(_, e)| match e {
                WmEvent::OverviewActivationTarget(target) => Some(target),
                _ => None,
            })
            .expect("empty workspaces must acknowledge preparation too");
        assert_eq!(empty_target.workspace, empty);
        assert!(empty_target.window.is_none() && empty_target.frames.is_empty());
    }
}

#[test]
fn display_refresh_reapplies_frames_when_macos_resized_windows_without_notification() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1920., 1039.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(5));
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Scrolling,
    });
    apps.simulate_until_quiet(&mut reactor);
    let expected: Vec<_> = apps.windows.iter().map(|(&wid, window)| (wid, window.frame)).collect();
    assert!(expected.iter().any(|(_, frame)| {
        crate::model::hidden_window_placement::HiddenWindowPlacement::is_hidden(screen, *frame, &[])
    }));
    // macOS can resize windows during hotplug without a usable AX notification.
    // Keep both Rift's observed frame and its transaction cache unchanged.
    for window in apps.windows.values_mut() {
        window.frame.size.height = 1065.;
    }
    let mut snapshot =
        forwarded_space_state(make_screen_snapshots(vec![screen], vec![Some(space)]));
    snapshot.display_set_changed = true;
    snapshot.should_force_refresh_layout = true;
    snapshot.membership_complete = false;
    reactor.handle_event(Event::SpaceStateChanged(snapshot));
    apps.simulate_until_quiet(&mut reactor);
    for (wid, frame) in expected {
        assert!(
            apps.windows[&wid].frame.same_as(frame),
            "stale frame for {wid:?}: {:?}",
            apps.windows[&wid].frame
        );
    }
}

mod claims;
mod commands;
mod focus_rules;
mod frame_path;
mod ipc_contract;
mod pointer_drags;
mod slots;
mod walkers;

#[test]
fn indexed_moves_reject_ambiguous_windows_and_prefer_the_command_space() {
    let mut reactor = test_reactor();
    let [source, target, first_home, second_home] = [1, 2, 3, 4].map(SpaceId::new);
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(source), Some(target)],
        |state| state.command_space = Some(source),
    ));
    let windows = [WindowId::new(1, 1), WindowId::new(2, 1)];
    let homes = [first_home, second_home].map(|space| reactor.test_workspace(space, 0));
    for (i, window) in windows.into_iter().enumerate() {
        reactor.add_test_window(window, WindowServerId::new(100 + i as u32), None, shared_left());
        assert!(reactor.assign_test_window_to_workspace(
            [first_home, second_home][i],
            window,
            homes[i]
        ));
    }

    let move_to_display = || {
        Event::Command(Command::Reactor(ReactorCommand::MoveWindowToDisplay {
            selector: DisplaySelector::Index(1),
            window_id: Some(1),
        }))
    };
    reactor.handle_event(move_to_display());
    assert_eq!(
        windows.map(|window| reactor.state.windows.workspace_for_window(window)),
        homes.map(Some)
    );

    reactor.handle_event(Event::Command(Command::Layout(
        LayoutCommand::MoveWindowToWorkspace {
            workspace: WorkspaceSelector::Index(1),
            follow: false,
            window_id: Some(1),
        },
    )));
    assert_eq!(
        windows.map(|window| reactor.state.windows.workspace_for_window(window)),
        homes.map(Some)
    );

    let source_workspace = reactor.test_workspace(source, 0);
    assert!(reactor.assign_test_window_to_workspace(source, windows[0], source_workspace));
    reactor.handle_event(move_to_display());
    assert_eq!(reactor.assigned_space_for_window_id(windows[0]), Some(target));
    assert_eq!(
        reactor.assigned_space_for_window_id(windows[1]),
        Some(second_home)
    );
}

#[test]
fn explicit_move_places_a_minimized_window_on_its_new_display_after_restore() {
    for floating in [false, true] {
        let (mut apps, mut reactor, _, target) = two_displays(shared_settings());
        let window = WindowId::new(1, 1);
        if floating {
            reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        }
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::WindowMinimized(window));
        apps.simulate_until_quiet(&mut reactor);
        let minimized_frame = apps.windows[&window].frame;
        reactor.handle_event(Event::Command(Command::Reactor(
            ReactorCommand::MoveWindowToDisplay {
                selector: DisplaySelector::Index(1),
                window_id: Some(window.idx.get()),
            },
        )));
        apps.simulate_until_quiet(&mut reactor);

        let destination =
            reactor.layout_manager.layout_engine.workspaces().active_workspace(target);
        assert!(destination.is_some());
        assert_eq!(reactor.state.windows.workspace_for_window(window), destination);
        assert_eq!(apps.windows[&window].frame, minimized_frame);
        assert!(!has_window_in_layout(
            &mut reactor,
            target,
            shared_right(),
            window
        ));

        reactor.handle_event(Event::WindowDeminiaturized(window));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(reactor.state.windows.workspace_for_window(window), destination);
        assert_eq!(
            has_window_in_layout(&mut reactor, target, shared_right(), window),
            !floating,
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.is_window_floating(window),
            floating
        );
        assert!(shared_right().contains(apps.windows[&window].frame.mid()));
    }
}

#[test]
fn master_restore_returns_a_window_to_the_display_it_was_saved_on() {
    let (mut apps, mut reactor, a, b) = two_displays(Default::default());
    let window = WindowId::new(1, 1);
    reactor.state.windows.window_mut(window).unwrap().info.bundle_id = Some("com.example".into());
    let path = std::env::temp_dir().join(format!("rift-displays-{}.ron", std::process::id()));
    let engine = &reactor.layout_manager.layout_engine;
    engine
        .save_current_layout(path.clone(), &reactor.state.windows, Some(a))
        .unwrap();
    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::MoveWindowToDisplay {
            selector: DisplaySelector::Index(1),
            window_id: Some(1),
        },
    )));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(b));

    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::RestoreLayout {
        path: path.clone(),
        scope: layout::RestoreScope::Displays,
        source: layout::RestoreSource::CurrentSpace,
    })));
    let _ = std::fs::remove_file(path);

    assert_eq!(reactor.assigned_space_for_window_id(window), Some(a));
    let pending = reactor.state.windows.record(window).unwrap().pending_transfer();
    assert_eq!(pending.map(|transfer| transfer.requested_space), Some(a));
}

#[test]
fn master_restore_returns_a_floating_window_to_its_saved_frame() {
    let (mut apps, mut reactor, a, b) = two_displays(Default::default());
    let window = WindowId::new(1, 1);
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    let saved = CGRect::new(CGPoint::new(200., 100.), CGSize::new(300., 200.));
    let state = reactor.state.windows.window_mut(window).unwrap();
    state.info.bundle_id = Some("com.example".into());
    state.frame_monotonic = saved;
    let path = std::env::temp_dir().join(format!("rift-floating-{}.ron", std::process::id()));
    let engine = &reactor.layout_manager.layout_engine;
    engine
        .save_current_layout(path.clone(), &reactor.state.windows, Some(a))
        .unwrap();
    reactor.handle_event(Event::Command(Command::Reactor(
        ReactorCommand::MoveWindowToDisplay {
            selector: DisplaySelector::Index(1),
            window_id: Some(1),
        },
    )));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(b));
    // A projection intent from the session being replaced must not outlive the restore.
    let stale = CGRect::new(CGPoint::new(600., 500.), CGSize::new(300., 200.));
    reactor.state.windows.clear_floating_display_geometry(window);
    reactor.state.windows.project_floating_frame(
        window,
        stale,
        Some(shared_left()),
        shared_right(),
    );

    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::RestoreLayout {
        path: path.clone(),
        scope: layout::RestoreScope::Displays,
        source: layout::RestoreSource::CurrentSpace,
    })));
    let _ = std::fs::remove_file(path);

    let pending = reactor.state.windows.record(window).unwrap().pending_transfer();
    assert_eq!(
        pending.and_then(|transfer| transfer.requested_frame),
        Some(saved)
    );
}

#[test]
fn ax_dialog_is_unmanaged_and_blocks_mouse_focus_until_hidden() {
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1512., 982.))],
        vec![Some(space)],
    ));
    reactor.handle_events(apps.make_app(1, make_windows(1)));
    let target = WindowId::new(1, 1);
    let about = WindowId::new(2, 1);
    let mut info = make_windows(1).remove(0);
    info.bundle_id = Some("com.test.dialog".into());
    info.ax_role = Some("AXWindow".into());
    info.ax_subrole = Some("AXDialog".into());
    info.is_resizable = false;
    info.title.clear();
    info.frame = CGRect::new(CGPoint::new(616., 144.), CGSize::new(280., 503.));
    reactor.handle_events(apps.make_app_with_opts(2, vec![info], Some(about), true, true));
    reactor.handle_event(Event::ApplicationGloballyActivated(2));
    assert!(!reactor.state.windows.window(about).unwrap().is_admitted());
    assert!(reactor.test_workspace_for_window(space, about).is_none());
    assert!(reactor.transient_blocks_mouse_focus());
    let (raise_tx, mut raise_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_tx;
    reactor.handle_event(Event::MouseMoved(reactor.test_window_server_id(target)));
    assert!(raise_rx.try_recv().is_err());
    let wsid = reactor.test_window_server_id(about);
    reactor.handle_event(Event::WindowServerHidden(wsid));
    assert!(!reactor.transient_blocks_mouse_focus());
    assert!(reactor.should_raise_on_mouse_over(target, Some(space)));
    reactor.handle_event(Event::WindowServerUnhidden(wsid));
    assert!(reactor.transient_blocks_mouse_focus());
    reactor.handle_event(Event::WindowClosed(wsid));
    assert!(!reactor.transient_blocks_mouse_focus());

    let mut dialog = make_windows(1).remove(0);
    dialog.ax_role = Some("AXWindow".into());
    dialog.ax_subrole = Some("AXDialog".into());
    dialog.sys_id = Some(WindowServerId::new(20002));
    let created = WindowId::new(2, 2);
    reactor.handle_event(Event::WindowCreated(created, dialog, None, None));
    assert!(reactor.transient_blocks_mouse_focus());
    reactor.handle_event(Event::WindowDestroyed(created));
    assert!(!reactor.transient_blocks_mouse_focus());

    let mut report = make_windows(1).remove(0);
    report.bundle_id = Some("com.test.dialog".into());
    report.ax_role = Some("AXWindow".into());
    report.ax_subrole = Some("AXStandardWindow".into());
    report.is_resizable = true;
    let primary = WindowId::new(3, 1);
    reactor.handle_events(apps.make_app_with_opts(3, vec![report], Some(primary), true, true));
    reactor.handle_event(Event::ApplicationGloballyActivated(3));
    assert!(reactor.state.windows.window(primary).unwrap().is_admitted());
    assert!(reactor.test_workspace_for_window(space, primary).is_some());
    assert!(!reactor.transient_blocks_mouse_focus());
}

#[test]
fn native_only_transient_appearance_preserves_discovery_and_scopes_hover_cancellation() {
    for background in [false, true] {
        let (_, mut reactor, space, main, mut info) = pending_activation_context();
        if background {
            info.pid += 1;
        }
        let token = reactor.mouse_raise_token.clone();
        reactor.transient_focus.native(info.id, info.pid, space, true);
        let app = reactor.app_manager.apps.get(&info.pid).is_some();
        if !app {
            reactor.add_test_app(info.pid);
        }
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_native_appearance(
                changes,
                info.id,
                space,
                SpaceEventKind::User,
                topology_workflow::WindowServerAppearedObservations {
                    resolved_space: Some(space),

                    last_known_user_space: Some(space),
                    window_server_info: Some(info),
                },
            )
        });
        assert!(reactor.window_inventory_manager.in_flight.contains_key(&info.pid));
        assert!(reactor.state.windows.tracked_window_id(info.id).is_none());
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        assert_eq!(token.is_cancelled(), !background);
        reactor.discover_test_windows(main.pid, vec![], vec![main]);
        assert!(
            reactor
                .notification_manager
                .last_sls_notification_ids
                .contains(&info.id.as_u32()),
            "native-only transients need lifecycle notifications too"
        );
        reactor.handle_event(Event::ApplicationGloballyActivated(info.pid));
        assert!(reactor.transient_blocks_mouse_focus());
        reactor.handle_event(Event::ApplicationGloballyActivated(main.pid));
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        // Attached sheets/popovers are classified by the appearance query but
        // excluded from the parent-filtered manageable-window Space inventory.
        let main_wsid = reactor.test_window_server_id(main);
        assert!(reactor.state.windows.is_window_visible(main_wsid));
        reactor.space_state.membership_complete = true;
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_authoritative_active_window_snapshot(changes, vec![], false, &[])
        });
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        assert!(
            !reactor.state.windows.is_window_visible(main_wsid),
            "ordinary snapshot absence must still hide normal windows"
        );
        reactor.handle_event(Event::WindowServerHidden(info.id));
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_authoritative_active_window_snapshot(changes, vec![], false, &[])
        });
        assert!(!reactor.transient_blocks_mouse_focus());
        reactor.handle_event(Event::WindowServerUnhidden(info.id));
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        window_server::set_window_spaces_override(info.id, Some(vec![99]));
        reactor.handle_event(Event::WindowServerDestroyed(
            info.id,
            space,
            SpaceEventKind::User,
        ));
        window_server::set_window_spaces_override(info.id, None);
        assert!(!reactor.transient_blocks_mouse_focus());
        assert!(reactor.transient_focus.windows.contains_key(&info.id));
        // A delayed departure from the old Space must preserve a visible return.
        window_server::set_window_spaces_override(info.id, Some(vec![space.get()]));
        reactor.handle_event(Event::WindowServerDestroyed(
            info.id,
            SpaceId::new(99),
            SpaceEventKind::User,
        ));
        window_server::set_window_spaces_override(info.id, None);
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        reactor.handle_event(Event::WindowServerAppeared(info.id, space, SpaceEventKind::User));
        assert!(!reactor.transient_blocks_mouse_focus());
        reactor.transient_focus.native(info.id, info.pid, space, true);
        assert_eq!(reactor.transient_blocks_mouse_focus(), !background);
        reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        assert!(reactor.refreshes_blocked());
        reactor.handle_loop_event(Event::WindowClosed(info.id));
        assert!(!reactor.transient_blocks_mouse_focus());
        assert!(reactor.state.windows.contains_window(main));
        reactor.transient_focus.native(info.id, info.pid, space, true);
        reactor.handle_event(Event::ApplicationThreadTerminated(info.pid));
        assert!(!reactor.transient_blocks_mouse_focus());
    }
}

#[test]
fn admission_loss_suspends_membership_until_return_or_destruction() {
    // `kept`: the fork does not take admission away for these (retargeted
    // from upstream, which suspends every row). A root `AXWindow` that was
    // standard and is re-reported as not standard is a document under one of
    // its app's modals, and keeps its place (WL-04); a `manage = true` rule
    // admits a root window whatever its subrole (WL-03). A sheet, a popover
    // and a window that stopped being root have really changed shape.
    for (role, subrole, standard, root, manage, kept) in [
        ("AXWindow", "AXDialog", false, true, None, true),
        ("AXWindow", "AXSystemDialog", false, true, Some(true), true),
        ("AXSheet", "", false, false, Some(true), false),
        ("AXPopover", "", false, false, Some(true), false),
        ("AXWindow", "AXStandardWindow", false, true, None, true),
        ("AXWindow", "AXStandardWindow", true, false, None, false),
    ] {
        let cfg = crate::common::config::VirtualWorkspaceSettings {
            default_workspace_count: 2,
            app_rules: vec![crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp2".into()),
                manage,
                ..Default::default()
            }],
            ..Default::default()
        };
        let mut reactor = test_reactor_with_workspace_settings(&cfg);
        let mut apps = Apps::new();
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(
            &mut reactor,
            CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.)),
            space,
            2,
            make_windows(1),
        );
        let wid = WindowId::new(2, 1);
        let home = reactor.test_workspace_for_window(space, wid).unwrap();
        let other = reactor.test_workspace(space, 1);
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(1));
        let original = reactor.state.windows.window(wid).unwrap().info.clone();
        let mut info = original.clone();
        info.ax_role = Some(role.into());
        info.ax_subrole = Some(subrole.into());
        info.is_standard = standard;
        info.is_root = root;
        let popup = WindowId::new(2, 2);
        let mut popup_info = info.clone();
        popup_info.sys_id = Some(WindowServerId::new(20002));
        if kept {
            reactor.discover_test_windows(
                2,
                vec![(wid, info.clone()), (popup, popup_info.clone())],
                vec![],
            );
            assert!(reactor.state.windows.is_admitted(wid), "{role}/{subrole}");
            assert_eq!(reactor.test_workspace_for_window(space, wid), Some(home));
            continue;
        }
        for _ in 0..2 {
            reactor.discover_test_windows(
                2,
                vec![(wid, info.clone()), (popup, popup_info.clone())],
                vec![],
            );
            assert!(!reactor.state.windows.is_admitted(wid));
            assert_eq!(reactor.test_workspace_for_window(space, wid), Some(home));
            assert!(reactor.test_workspace_for_window(space, popup).is_none());
            assert_eq!(
                reactor.state.windows.window(wid).unwrap().info.ax_subrole,
                info.ax_subrole
            );
        }
        let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
        // Selecting the owning workspace must not resume an inadmissible window.
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(0));
        assert!(!reactor.state.windows.is_admitted(wid));
        assert!(!has_window_in_layout(&mut reactor, space, screen, wid));
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(1));
        reactor.discover_test_windows(2, vec![(wid, original)], vec![popup]);
        assert!(reactor.state.windows.is_admitted(wid));
        assert_eq!(reactor.test_workspace_for_window(space, wid), Some(home));
        assert_eq!(
            reactor.layout_manager.layout_engine.workspaces().active_workspace(space),
            Some(other)
        );
        reactor.handle_test_workspace_command(space, &LayoutCommand::SwitchToWorkspace(0));
        assert!(has_window_in_layout(&mut reactor, space, screen, wid));
        // Permanent destruction must still discard retained ownership.
        reactor.discover_test_windows(2, vec![(wid, info)], vec![popup]);
        reactor.handle_event(Event::WindowDestroyed(wid));
        assert!(reactor.test_workspace_for_window(space, wid).is_none());
        assert!(!reactor.state.windows.contains_window(wid));
    }
}

#[test]
fn ax_reclassification_updates_blocking_and_preserves_native_only_identity() {
    let (mut apps, mut reactor) = test_context();
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(
        vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.))],
        vec![Some(space)],
    ));
    apps.make_app_and_settle(&mut reactor, 2, make_windows(1));
    reactor.handle_event(Event::ApplicationGloballyActivated(2));
    let wid = WindowId::new(2, 1);
    let wsid = reactor.test_window_server_id(wid);
    let mut info = reactor.state.windows.window(wid).unwrap().info.clone();
    info.ax_role = Some("AXWindow".into());
    info.ax_subrole = Some("AXDialog".into());
    reactor.discover_test_windows(2, vec![(wid, info.clone())], vec![]);
    assert!(reactor.transient_blocks_mouse_focus());
    assert!(!reactor.state.windows.window(wid).unwrap().is_admitted());
    info.ax_subrole = Some("AXStandardWindow".into());
    reactor.discover_test_windows(2, vec![(wid, info.clone())], vec![]);
    assert!(!reactor.transient_blocks_mouse_focus());
    assert!(reactor.state.windows.window(wid).unwrap().is_admitted());
    let mut native = reactor.state.windows.get_window_server_info(wsid).unwrap();
    reactor.transient_focus.native(native.id, native.pid, space, true);
    // Missing AX role metadata cannot erase positive native evidence.
    info.ax_role = None;
    info.ax_subrole = None;
    reactor.discover_test_windows(2, vec![(wid, info)], vec![]);
    assert!(reactor.transient_blocks_mouse_focus());
    reactor.state.windows.reconcile_ax_identity(wid, Some(WindowServerId::new(999)));
    assert!(reactor.state.windows.tracked_window_id(wsid).is_none());
    assert!(reactor.transient_blocks_mouse_focus());
    reactor.handle_event(Event::WindowClosed(wsid));
    assert!(!reactor.transient_blocks_mouse_focus());
    native.id = WindowServerId::new(999);
    reactor.transient_focus.native(native.id, native.pid, space, true);
    reactor.state.windows.track_window_server_info(native);
    reactor.state.windows.observe_native_space(native.id, space, true);
    assert!(reactor.transient_blocks_mouse_focus());
    window_server::set_window_spaces_override(native.id, Some(vec![]));
    window_server::set_window_ordered_in_override(native.id, Some(false));
    reactor.handle_event(Event::WindowServerDestroyed(
        native.id,
        space,
        SpaceEventKind::User,
    ));
    window_server::set_window_spaces_override(native.id, None);
    window_server::set_window_ordered_in_override(native.id, None);
    assert!(!reactor.transient_blocks_mouse_focus());
    assert!(!reactor.state.windows.contains_window(wid));
}

#[test]
fn native_admission_veto_survives_manage_rule() {
    let (mut apps, mut reactor, space, main, _) = pending_activation_context();
    let id = WindowServerId::new(20003);
    reactor.transient_focus.native(id, main.pid, space, true);
    let wid = WindowId::new(main.pid, 3);
    let mut info = make_windows(1).remove(0);
    info.sys_id = Some(id);
    info.ax_role = Some("AXWindow".into());
    info.ax_subrole = Some("AXStandardWindow".into());
    reactor.handle_event(Event::WindowCreated(wid, info, None, None));
    let window = reactor.state.windows.window_mut(wid).unwrap();
    window.manage_override = Some(true);
    assert!(!window.is_admitted());
    assert!(reactor.test_workspace_for_window(space, wid).is_none());
    reactor.handle_event(Event::WindowServerHidden(id));
    assert!(reactor.test_workspace_for_window(space, wid).is_none());
    reactor.handle_event(Event::WindowServerAppeared(id, space, SpaceEventKind::User));
    assert!(reactor.test_workspace_for_window(space, wid).is_none());
    reactor.transient_focus.native(id, main.pid, space, false);
    reactor.handle_event(Event::WindowServerAppeared(id, space, SpaceEventKind::User));
    assert!(reactor.test_active_workspace_windows(space).contains(&wid));
    let layouts = reactor.layout_calculations.len();
    reactor.handle_event(Event::WindowServerAppeared(id, space, SpaceEventKind::User));
    assert_eq!(reactor.layout_calculations.len(), layouts);
    apps.simulate_until_quiet(&mut reactor);
}

#[test]
fn manage_rule_admits_a_window_ax_reports_as_a_dialog() {
    let space = SpaceId::new(1);
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
    for (manage, admitted) in [(Some(true), true), (None, false)] {
        let cfg = crate::common::config::VirtualWorkspaceSettings {
            app_rules: vec![crate::common::config::AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                manage,
                ..Default::default()
            }],
            ..Default::default()
        };
        let mut reactor = test_reactor_with_workspace_settings(&cfg);
        let mut apps = Apps::new();
        let mut info = make_window(1);
        info.ax_role = Some("AXWindow".into());
        info.ax_subrole = Some("AXDialog".into());
        info.is_standard = false;
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, vec![info]);
        let wid = WindowId::new(1, 1);
        assert_eq!(
            reactor.state.windows.is_admitted(wid),
            admitted,
            "manage = {manage:?} must decide admission for an AX dialog window"
        );
        // The focus guard only blocks while the app is globally frontmost.
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        assert_eq!(
            reactor.transient_blocks_mouse_focus(),
            !admitted,
            "manage = {manage:?} must decide whether the AX dialog blocks mouse focus"
        );
    }
}

#[test]
fn only_current_actor_exit_clears_native_blockers() {
    let (_, mut reactor, space, main, info) = pending_activation_context();
    let active = reactor.app_manager.apps[&main.pid].handle.clone();
    let (stale, _) = AppThreadHandle::channel();
    reactor.transient_focus.native(info.id, main.pid, space, true);
    reactor.handle_event(Event::AppActorExited(main.pid, stale));
    assert!(reactor.transient_blocks_mouse_focus());
    reactor.handle_event(Event::AppActorExited(main.pid, active));
    assert!(!reactor.transient_blocks_mouse_focus());
}

#[test]
fn rule_owned_window_survives_late_cross_display_notifications() {
    use crate::layout_engine::systems::LayoutSystem;
    let mut settings = shared_settings();
    settings.app_rules = vec![crate::common::config::AppWorkspaceRule {
        app_id: Some("com.testapp1".into()),
        workspace: Some(WorkspaceSelector::Index(1)),
        ..Default::default()
    }];
    let (mut apps, mut reactor, a, b) = two_displays(settings);
    let window = WindowId::new(1, 1002);
    let wsid = WindowServerId::new(1002);
    let frame = CGRect::new(CGPoint::new(1500., 200.), CGSize::new(400., 400.));
    reactor.handle_event(Event::WindowCreated(
        window,
        make_window_info(frame, Some(wsid), "Ghostty", None),
        None,
        None,
    ));
    assert_eq!(
        reactor.assigned_space_for_window_id(window),
        Some(a),
        "creation finalization"
    );
    let owner = reactor.state.windows.workspace_for_window(window).unwrap();
    for _ in 0..2 {
        reactor.handle_event(Event::WindowServerAppeared(wsid, b, SpaceEventKind::User));
        assert_eq!(
            reactor.state.windows.workspace_for_window(window),
            Some(owner),
            "late appearance"
        );
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(b, window));
        assert_eq!(
            reactor.state.windows.workspace_for_window(window),
            Some(owner),
            "duplicate add"
        );
        reactor.commit_test(|reactor, changes| {
            reactor.reconcile_windows_in_authoritative_active_snapshot(
                changes,
                &[(wsid, Some(b))],
                &[],
            )
        });
        assert_eq!(
            reactor.state.windows.workspace_for_window(window),
            Some(owner),
            "pending snapshot"
        );
    }
    apps.simulate_until_quiet(&mut reactor);
    let workspace = &reactor.layout_manager.layout_engine.workspaces()[owner];
    assert!(
        workspace
            .layout_system
            .contains_window(workspace.active_layout().unwrap(), window)
    );
    assert_eq!(reactor.assigned_space_for_window_id(window), Some(a));
    assert!(shared_left().contains(apps.windows[&window].frame.mid()));
    reactor.handle_event(space_state_event_with(
        vec![shared_left(), shared_right()],
        vec![Some(a), Some(b)],
        |s| {
            s.membership_complete = true;
            s.active_window_spaces.insert(wsid, a);
        },
    ));
    assert!(reactor.state.windows.record(window).unwrap().pending_transfer().is_none());
    let before = test_layout(&mut reactor, a, shared_left());
    let focused = reactor.layout_manager.layout_engine.focused_window();
    apps.requests();
    for _ in 0..2 {
        reactor.handle_event(Event::WindowServerAppeared(wsid, b, SpaceEventKind::User));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(b, window));
    }
    assert_eq!(reactor.layout_manager.layout_engine.focused_window(), focused);
    assert!(reactor.state.windows.record(window).unwrap().pending_transfer().is_none());
    assert!(apps.requests().is_empty(), "duplicates must not write geometry");
    assert_eq!(reactor.state.windows.workspace_for_window(window), Some(owner));
    assert_eq!(test_layout(&mut reactor, a, shared_left()), before);
}

#[test]
fn native_fullscreen_restores_middle_window_exactly_across_notification_orderings() {
    use crate::model::window_store::InventoryWindowObservation;
    for mode in [
        LayoutMode::Bsp,
        LayoutMode::Traditional,
        LayoutMode::Stack,
        LayoutMode::MasterStack,
        LayoutMode::Scrolling,
    ] {
        for early in 0..8 {
            let mut apps = Apps::new();
            let mut reactor = test_reactor();
            let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.));
            let space = SpaceId::new(1);
            let fullscreen = SpaceId::new(0x400000001);
            reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
            reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                workspace: None,
                mode,
            });
            apps.make_app_and_settle(&mut reactor, 1, make_windows(3));
            let window = WindowId::new(1, 2);
            let wsid = reactor.test_window_server_id(window);
            let original = test_layout(&mut reactor, space, screen);
            let native_frames: Vec<_> =
                original.iter().map(|(wid, _)| (*wid, apps.windows[wid].frame)).collect();
            let topology =
                reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows);
            if early >= 6 {
                reactor.mark_test_window_visible_in_space(wsid, space);
            }
            if early == 1 || early >= 6 {
                reactor.commit_test(|reactor, changes| {
                    reactor.reconcile_native_departure(
                        changes,
                        wsid,
                        space,
                        SpaceEventKind::User,
                        topology_workflow::WindowServerDestroyedObservations {
                            resolved_space: Some(space),

                            ordered_in: Some(false),
                            suitable: Some(true),
                        },
                    )
                });
            } else if early == 2 {
                let retired = reactor.state.windows.inventory_retirements(
                    1,
                    [WindowId::new(1, 1), WindowId::new(1, 3)],
                    |_| false,
                    |_, info| InventoryWindowObservation {
                        info,
                        suitable: Some(true),
                        ordered_in: Some(false),
                    },
                );
                assert!(retired.is_empty(), "ordered out is not closed");
            }
            if early >= 6 {
                // The log reports native departure, then an ordered-out resize
                // to the fullscreen content rect before fullscreen membership.
                reactor.handle_event(Event::WindowServerHidden(wsid));
                reactor.handle_event(Event::WindowFrameChanged(
                    window,
                    CGRect::new(CGPoint::new(0., 1.), CGSize::new(1000., 999.)),
                    Some(reactor.transaction_manager.get_last_sent_txid(wsid)),
                    Requested(false),
                    Some(if early == 7 {
                        MouseState::Down
                    } else {
                        MouseState::Up
                    }),
                ));
                if early == 7 {
                    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
                }
            }
            if early == 3 || early == 4 {
                reactor.space_state.fullscreen_spaces.insert(fullscreen);
                if early == 4 {
                    crate::sys::window_server::set_window_spaces_override(
                        wsid,
                        Some(vec![fullscreen.get()]),
                    );
                }
                // Native membership can lose the window before fullscreen entry
                // or an ordered-out notification identifies the transition.
                reactor
                    .reconcile_test_membership(space, &[WindowId::new(1, 1), WindowId::new(1, 3)]);
                if early == 3 {
                    assert!(
                        !reactor.state.windows.is_temporarily_unavailable(window),
                        "fullscreen topology alone does not identify this window as fullscreen"
                    );
                }
                if early == 4 {
                    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(1));
                    reactor.handle_test_layout_command(LayoutCommand::SwitchToWorkspace(0));
                    assert!(
                        !has_window_in_layout(&mut reactor, space, screen, window),
                        "fullscreen must not leave an empty tile after workspace activation: {mode:?}"
                    );
                    crate::sys::window_server::set_window_spaces_override(wsid, None);
                }
            }
            window_server_appeared(&mut reactor, wsid, fullscreen, SpaceEventKind::Fullscreen);
            window_server_appeared(&mut reactor, wsid, space, SpaceEventKind::User);
            if early == 5 {
                // Exit is visible to the live query before the Space inventory catches up.
                reactor.space_state.fullscreen_spaces.clear();
                crate::sys::window_server::set_window_spaces_override(
                    wsid,
                    Some(vec![space.get()]),
                );
                reactor
                    .reconcile_test_membership(space, &[WindowId::new(1, 1), WindowId::new(1, 3)]);
                window_server_appeared(&mut reactor, wsid, space, SpaceEventKind::User);
                let windows = (1..=3)
                    .map(|idx| {
                        let wid = WindowId::new(1, idx);
                        (wid, reactor.state.windows.window(wid).unwrap().info.clone())
                    })
                    .collect();
                reactor.discover_test_windows(1, windows, vec![]);
                crate::sys::window_server::set_window_spaces_override(wsid, None);
            }
            apps.simulate_until_quiet(&mut reactor);
            assert_eq!(
                test_layout(&mut reactor, space, screen),
                original,
                "{mode:?}, order={early}"
            );
            // Workspace switches and hiding during a stale snapshot can change focus.
            // The geometry assertions still require the exact original arrangement.
            if early < 4 {
                assert_eq!(
                    reactor
                        .layout_manager
                        .layout_engine
                        .serialize_to_string(&reactor.state.windows),
                    topology
                );
            }
            for (wid, frame) in native_frames {
                assert!(
                    apps.windows[&wid].frame.same_as(frame),
                    "native frame {mode:?} {wid:?}"
                );
            }
            // AX replacement must rekey the retained middle node in place.
            let replacement = WindowId::new(1, 99);
            let info = reactor.state.windows.window(window).unwrap().info.clone();
            reactor.discover_test_windows(1, vec![(replacement, info)], vec![
                WindowId::new(1, 1),
                WindowId::new(1, 3),
            ]);
            let rekeyed: Vec<_> = original
                .iter()
                .map(|&(wid, frame)| (if wid == window { replacement } else { wid }, frame))
                .collect();
            assert_eq!(test_layout(&mut reactor, space, screen), rekeyed);
            reactor.handle_event(Event::WindowClosed(wsid));
            assert!(!reactor.state.windows.contains_window(replacement));
            assert!(!has_window_in_layout(&mut reactor, space, screen, window));
        }
    }
}

#[test]
fn presentation_inventory_tracks_visibility_without_forgetting_layout() {
    // Application hiding uses the same AX suspension events as minimization.
    for native in [false, true] {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        let wid = WindowId::new(1, 1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
        let wsid = reactor.test_window_server_id(wid);
        let assignment = reactor.state.windows.workspace_for_window(wid);
        let positions = reactor
            .query_windows(Some(space))
            .iter()
            .map(|w| (w.id, w.layout_position))
            .collect::<Vec<_>>();
        assert!(reactor.query_window_info(wid).is_some());
        reactor.config.settings.ui.mission_control.enabled = true;
        let (wm_tx, mut wm_rx) = actor::channel();
        reactor.communication_manager.wm_sender = Some(wm_tx);
        for duplicate in [false, true] {
            if native {
                reactor.handle_event(Event::WindowServerHidden(wsid));
                if !duplicate {
                    assert!(!reactor.state.windows.is_temporarily_unavailable(wid));
                }
            }
            reactor.handle_event(Event::WindowMinimized(wid));
            assert_eq!(
                std::iter::from_fn(|| wm_rx.try_recv().ok())
                    .filter(|(_, e)| matches!(e, WmEvent::OverviewChanged))
                    .count(),
                usize::from(!duplicate),
            );
            assert!(reactor.query_window_info(wid).is_none());
            assert!(
                reactor
                    .query_workspaces(Some(space))
                    .iter()
                    .all(|ws| ws.windows.iter().all(|w| w.id != wid))
            );
            assert_eq!(reactor.state.windows.workspace_for_window(wid), assignment);
        }
        if native {
            reactor.handle_event(Event::WindowServerUnhidden(wsid));
            assert!(reactor.state.windows.is_temporarily_unavailable(wid));
        }
        reactor.handle_event(Event::WindowDeminiaturized(wid));
        apps.simulate_until_quiet(&mut reactor);
        assert!(reactor.query_window_info(wid).is_some());
        assert_eq!(reactor.state.windows.workspace_for_window(wid), assignment);
        assert_eq!(
            reactor
                .query_windows(Some(space))
                .iter()
                .map(|w| (w.id, w.layout_position))
                .collect::<Vec<_>>(),
            positions
        );
        reactor.handle_event(Event::WindowDestroyed(wid));
        assert!(reactor.query_window_info(wid).is_none());
        assert!(!reactor.state.windows.contains_window(wid));
    }
}

#[test]
fn a_saved_window_its_app_no_longer_reports_leaves_the_restored_stack() {
    // Spotify hides its window rather than closing it. The saved layout still
    // names that window, and it passes the startup check because the window
    // server still knows the id, so it is restored into its stack and waits
    // for Spotify's discovery to let it go. Spotify reports no windows at all,
    // and a windowless app's discovery used to end before saying it was done:
    // the hidden window stayed in the stack, and next_window stepped onto it
    // and raised nothing.
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let ghost = WindowId::new(2, 1);

    let saved = {
        let (mut apps, mut reactor) = (Apps::new(), test_reactor());
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        make_active_app(&mut apps, &mut reactor, 1, make_windows(2), None);
        make_active_app(&mut apps, &mut reactor, 2, make_windows(1), None);
        reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
            workspace: None,
            mode: LayoutMode::Stack,
        });
        apps.simulate_until_quiet(&mut reactor);
        reactor.layout_manager.layout_engine.serialize_to_string(&reactor.state.windows)
    };

    let restored = LayoutEngine::deserialize_from_str(&saved).unwrap();
    let (mut apps, mut reactor) = (Apps::new(), Reactor::new_for_test(restored));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    assert!(
        reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(space)
            .contains(&ghost),
        "the saved window should be restored into the stack before its app reports"
    );

    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), None);
    make_active_app(&mut apps, &mut reactor, 2, vec![], None);

    assert!(
        !reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(space)
            .contains(&ghost),
        "a saved window its app does not report must leave the stack"
    );
}

/// These two carried `#[serde(skip)]`, so the recorder dropped them and a trace
/// could not show where a window went when it entered or left a space. Native
/// fullscreen is decided here, so that was exactly the blind spot.
#[test]
fn window_server_space_events_survive_the_recorder() {
    let wsid = WindowServerId::new(7);
    let space = SpaceId::new(3);

    for event in [
        Event::WindowServerAppeared(wsid, space, SpaceEventKind::Fullscreen),
        Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User),
    ] {
        let json = serde_json::to_string(&event).expect("event must serialize into a trace");
        let back: Event = serde_json::from_str(&json).expect("event must replay from a trace");
        assert_eq!(format!("{back:?}"), format!("{event:?}"));
    }
}

/// Entering native fullscreen looks exactly like a close from the space the
/// window left: it stops being ordered in there. The window server still knows
/// it, though, and destroying it would drop its `WindowRecord` — `user_floating`
/// included — so it would come back for the app rules to re-float.
#[test]
fn user_space_window_server_destroyed_keeps_window_the_window_server_still_knows() {
    let mut reactor = test_reactor();
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space1 = SpaceId::new(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(23);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(space1)]));
    reactor.insert_test_window(wid, wsid, Some(space1), frame, true);
    reactor.state.windows.mark_window_visible(wsid);
    reactor.state.windows.set_user_floating(wid, false);

    // The window server still knowing the window is its calling it a
    // suitable window, stated here: synthetic id 23 can be a real desktop
    // window of the machine running the tests.
    crate::sys::window_server::set_window_suitability_override(wsid, Some(true));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    window_server_destroyed(&mut reactor, wsid, space1, SpaceEventKind::User);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_suitability_override(wsid, None);

    assert!(
        reactor.state.windows.contains_window(wid),
        "a window the window server still knows must not be retired"
    );
    assert_eq!(
        reactor.state.windows.user_floating(wid),
        Some(false),
        "the user's manual tile must survive the departure"
    );
    assert!(!reactor.state.windows.is_window_visible(wsid));
}

/// The same move with the window server saying the window has not left its
/// desktop is not a move of desktop. macOS relocates windows ahead of a
/// display change -- here Safari to x=2600, past the edge of the display rift
/// still knew -- while the window server keeps them on their desktop; read by
/// geometry, that took Safari out of its tree for good (`fast-churn`: "came
/// back floating").
#[test]
fn a_frame_move_the_window_server_does_not_confirm_keeps_the_desktop() {
    let (mut reactor, wid, wsid, space1, _space2, _initial_frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space1.get()]));
    let moved_frame = CGRect::new(
        CGPoint::new(screen2.origin.x + 100., 100.),
        CGSize::new(800., 600.),
    );

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved_frame,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));
    crate::sys::window_server::set_window_spaces_override(wsid, None);

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space1),
        "a frame moved onto the other display took the window off the desktop \
         the window server still has it on"
    );
}

/// A notice that a window appeared on a desktop, while the window server says
/// straight after that it is still on its old one, is a flicker when the
/// window server is moving windows for a display change. Taken at its word as
/// the external became main, it moved Safari into another desktop's tree
/// while every direct answer said it had not moved, and Safari stayed filed
/// there, apart from the rest (`become-main`).
#[test]
fn an_appearance_the_window_server_denies_mid_churn_is_not_a_move() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, _screen2) =
        reactor_with_window_on_space1_two_displays();
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space1.get()]));
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));

    reactor.handle_event(Event::WindowServerAppeared(wsid, space2, SpaceEventKind::User));

    crate::sys::display_churn::set_since_windows_last_moved(None);
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space1));
}

/// Outside a display change the notice stands, as before. Retargeted:
/// upstream files a window by the authoritative snapshot the notice asks
/// for, not by the notice itself, so the move lands with that snapshot.
#[test]
fn an_appearance_outside_a_churn_is_still_a_move() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, _screen2) =
        reactor_with_window_on_space1_two_displays();
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
    reactor.handle_event(Event::WindowServerAppeared(wsid, space2, SpaceEventKind::User));
    let frames: Vec<_> = reactor.space_state.screens.iter().map(|screen| screen.frame).collect();
    reactor.handle_event(space_state_event_with(
        frames,
        vec![Some(space1), Some(space2)],
        |state| {
            state.membership_complete = true;
            state.active_window_spaces.insert(wsid, space2);
        },
    ));
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
}

/// A write the app never answered does not block the next one. With a resize
/// kept on the books until its window reaches the frame, a write macOS
/// swallowed mid-churn stayed "already requested" for good: every arrange
/// after it skipped the window as redundant, and two TextEdits sat at the
/// cascaded frames macOS had put them in, over each other (`fast-churn`).
#[test]
fn an_unanswered_write_is_sent_again() {
    let (mut reactor, wid, wsid, space1, _space2, _frame) = reactor_with_window_on_space1();
    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.get_mut(&wid.pid).unwrap().handle =
        crate::actor::app::AppThreadHandle::new_for_test(app_tx);
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(space1, wid));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic =
        CGRect::new(CGPoint::new(337., 125.), CGSize::new(673., 439.));
    let _ = reactor.arrange_test(false, Some(space1));
    let first: Vec<CGRect> = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            Request::SetWindowFrames(frames, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| frame)
            }
            _ => None,
        })
        .collect();
    assert!(
        !first.is_empty(),
        "the first arrange must write, or this tests nothing"
    );

    // No answer; discovery reads the window where macOS left it; a while
    // later another arrange.
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic =
        CGRect::new(CGPoint::new(337., 125.), CGSize::new(673., 439.));
    reactor
        .transaction_manager
        .backdate_target(wsid, std::time::Duration::from_secs(2));
    let _ = reactor.arrange_test(false, Some(space1));
    let again = std::iter::from_fn(|| app_rx.try_recv().ok()).any(|(_, request)| match request {
        Request::SetWindowFrames(frames, ..) => frames.iter().any(|(w, _)| *w == wid),
        _ => false,
    });
    assert!(
        again,
        "a write left unanswered for two seconds was skipped as already requested"
    );
}

/// Safari's reply to a write it will not honour, as the guest recorded it:
/// rift asked for 486 wide, and the same transaction came back 574 wide twice,
/// once flagged as the requested frame with no button state and once with the
/// button up. The layout went on asking for 486 on every arrange after it, so
/// Safari sat 88px wider than its slot, over the edge of the display.
///
/// Reported twice under one transaction is still one asking, and one asking is
/// not enough: an app that has not applied a resize yet answers exactly like
/// this. Refused again when asked again, it is learnt.
#[test]
fn a_refusal_reported_twice_under_one_transaction_is_learnt() {
    let (mut reactor, wid, wsid, _space1, _space2, frame) = reactor_with_window_on_space1();
    let asked = CGRect::new(frame.origin, CGSize::new(486.0, 777.0));
    let got = CGRect::new(frame.origin, CGSize::new(574.0, 777.0));
    let refuse = |reactor: &mut Reactor| {
        let txid = reactor.transaction_manager.generate_next_txid(wsid);
        reactor.transaction_manager.store_txid(wsid, txid, asked);
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            got,
            Some(txid),
            Requested(true),
            None,
        ));
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            got,
            Some(txid),
            Requested(false),
            Some(MouseState::Up),
        ));
    };

    refuse(&mut reactor);
    assert_eq!(
        reactor.layout_manager.layout_engine.observed_min_size(wid),
        None,
        "one asking is not enough to tell a refusal from an app catching up"
    );

    refuse(&mut reactor);
    let learnt = reactor.layout_manager.layout_engine.observed_min_size(wid);
    assert!(
        learnt.is_some_and(|size| size.width >= 574.0),
        "a window that answered 574 to two requests for 486 was not taken to need 574: {learnt:?}"
    );
}

/// An app that answers one write with the size it still had, and the next
/// with the size it was asked for, was catching up, not refusing. Learnt from
/// the first reply, the old size became a minimum: a TextEdit asked for 651
/// tall answered the 1306 it still had, and its neighbours were laid out 80px
/// tall.
#[test]
fn an_app_catching_up_on_a_resize_is_not_given_a_minimum() {
    let (mut reactor, wid, wsid, _space1, _space2, frame) = reactor_with_window_on_space1();
    let asked = CGRect::new(frame.origin, CGSize::new(1268.0, 651.0));
    let still = CGRect::new(frame.origin, CGSize::new(1268.0, 1306.0));
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, asked);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        still,
        Some(txid),
        Requested(true),
        None,
    ));
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, asked);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        asked,
        Some(txid),
        Requested(true),
        None,
    ));
    // And a later, unrelated one-off must not find the old candidate waiting.
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, asked);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        still,
        Some(txid),
        Requested(true),
        None,
    ));

    assert_eq!(reactor.layout_manager.layout_engine.observed_min_size(wid), None);
}

/// The same refusal through a real arrange: the frame and transaction are
/// whatever rift actually sent, not ones stored by hand. Written while chasing
/// a guest run where Safari sat 88px wider than its slot; this path turned out
/// to be sound, and the overflow was a display too narrow for five windows'
/// minimums, which rift converges on by moving the split toward what the app
/// accepts. Kept because it is the path that matters and nothing else covers
/// it end to end.
///
/// The neighbour is load-bearing. A lone window is asked for the whole screen,
/// and a reply wider than the display is -- deliberately -- not taken for a
/// minimum at all, which would make this pass or fail for the wrong reason.
#[test]
fn a_refusal_to_a_real_arrange_is_learnt() {
    let (mut reactor, wid, wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.get_mut(&wid.pid).unwrap().handle =
        crate::actor::app::AppThreadHandle::new_for_test(app_tx);
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(space1, wid));
    // A neighbour, so the slot is half the screen and a refusal can fit on
    // the display. A lone window is asked for the whole screen, and a reply
    // wider than that is -- correctly -- not taken for a minimum at all.
    let neighbour = WindowId::new(wid.pid, 2);
    reactor.add_test_window(neighbour, WindowServerId::new(102), Some(space1), screen);
    let workspace = reactor.test_workspace(space1, 0);
    assert!(reactor.assign_test_window_to_workspace(space1, neighbour, workspace));
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(
        space1, neighbour,
    ));
    // Somewhere the layout will not already have it, so the arrange writes.
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic =
        CGRect::new(CGPoint::new(300., 300.), CGSize::new(200., 200.));
    let _ = reactor.arrange_test(false, Some(space1));

    let sent: Vec<(CGRect, TransactionId)> = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            Request::SetWindowFrames(frames, txid, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| (frame, txid))
            }
            _ => None,
        })
        .collect();
    let Some(&(asked, txid)) = sent.last() else {
        panic!("the arrange must write the window, or there is nothing to refuse");
    };
    let _ = (screen, wsid);
    let got = CGRect::new(
        asked.origin,
        CGSize::new(asked.size.width + 88.0, asked.size.height),
    );

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        got,
        Some(txid),
        Requested(true),
        None,
    ));
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        got,
        Some(txid),
        Requested(false),
        Some(MouseState::Up),
    ));
    assert_eq!(
        reactor.layout_manager.layout_engine.observed_min_size(wid),
        None,
        "learnt from a single asking"
    );

    // Asked again -- the first refusal cleared the write's target, so the
    // arrange writes rather than skipping it as already requested -- and
    // refused again.
    let _ = reactor.arrange_test(false, Some(space1));
    let again: Vec<(CGRect, TransactionId)> = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            Request::SetWindowFrames(frames, txid, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| (frame, txid))
            }
            _ => None,
        })
        .collect();
    let Some(&(_, second)) = again.last() else {
        panic!("the refusal did not lead to the window being asked again");
    };
    assert_ne!(second, txid);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        got,
        Some(second),
        Requested(true),
        None,
    ));

    let learnt = reactor.layout_manager.layout_engine.observed_min_size(wid);
    assert!(
        learnt.is_some_and(|size| size.width >= got.size.width - 0.5),
        "asked for {} and answered {}, but the minimum learnt is {learnt:?}",
        asked.size.width,
        got.size.width
    );
}

/// A window the window server is moving for a display change reports sizes
/// macOS gave it, not ones its app insists on. Learnt as a refusal, the size
/// became a minimum: in the VM, a TextEdit asked for 536 wide mid-unplug
/// answered 673 -- the width it had on the other display -- and rift would not
/// lay it out narrower until it happened to be seen smaller.
#[test]
fn a_size_answered_while_the_window_server_moves_windows_is_not_learnt() {
    // macOS resizes a window it moves to another display, so a reply wider
    // than asked is its doing, not the app refusing.
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(200),
    ));
    let (mut reactor, wid, wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.get_mut(&wid.pid).unwrap().handle =
        crate::actor::app::AppThreadHandle::new_for_test(app_tx);
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(space1, wid));
    // A neighbour, so the slot is half the screen and a refusal can fit on
    // the display. A lone window is asked for the whole screen, and a reply
    // wider than that is -- correctly -- not taken for a minimum at all.
    let neighbour = WindowId::new(wid.pid, 2);
    reactor.add_test_window(neighbour, WindowServerId::new(102), Some(space1), screen);
    let workspace = reactor.test_workspace(space1, 0);
    assert!(reactor.assign_test_window_to_workspace(space1, neighbour, workspace));
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(
        space1, neighbour,
    ));
    // Somewhere the layout will not already have it, so the arrange writes.
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic =
        CGRect::new(CGPoint::new(300., 300.), CGSize::new(200., 200.));
    let _ = reactor.arrange_test(false, Some(space1));

    let sent: Vec<(CGRect, TransactionId)> = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            Request::SetWindowFrames(frames, txid, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| (frame, txid))
            }
            _ => None,
        })
        .collect();
    let Some(&(asked, txid)) = sent.last() else {
        panic!("the arrange must write the window, or there is nothing to refuse");
    };
    let _ = (screen, wsid);
    let got = CGRect::new(
        asked.origin,
        CGSize::new(asked.size.width + 88.0, asked.size.height),
    );

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        got,
        Some(txid),
        Requested(true),
        None,
    ));
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        got,
        Some(txid),
        Requested(false),
        Some(MouseState::Up),
    ));

    crate::sys::display_churn::set_since_windows_last_moved(None);
    let learnt = reactor.layout_manager.layout_engine.observed_min_size(wid);
    assert_eq!(
        learnt, None,
        "a size answered mid-churn ({} for {}) was taken for the app's minimum",
        got.size.width, asked.size.width
    );
}

/// A window aftercare sends home must be taken to have arrived there.
///
/// Aftercare runs after the return pass, for a window the window server put on
/// the wrong desktop. The pass registers every window it sends, so the report
/// of the window arriving wins over a frame write still pending for the tree
/// it left; aftercare did not register its sends. So the arrival was overruled,
/// rift kept the window in the tree it had left, the next departure recorded
/// that tree as its home, and the next aftercare moved it onto it -- one
/// desktop further per plug and unplug, measured in the guest across six
/// cycles, ending with the window in no tree on a stand-in nobody shows.
#[test]
fn a_window_aftercare_sends_home_is_taken_to_have_arrived_there() {
    use crate::sys::scripting_addition::test_hooks as sa;
    let (mut reactor, wid, wsid, space1, space2, frame) = reactor_with_window_on_space1();
    sa::set_available(true);
    crate::sys::display_churn::set_since_windows_last_moved(Some(
        std::time::Duration::from_millis(50),
    ));
    reactor.display_archive.aftercare =
        Some(crate::actor::reactor::display_record::Aftercare::for_test(
            std::iter::once((wid, space2)).collect(),
        ));

    // The window server has it on space1 after the return; its home is space2.
    reactor.correct_straggler_after_return(wid, space1);
    assert!(
        sa::window_moves().contains(&(wsid.as_u32(), space2.get())),
        "aftercare must send the window home"
    );

    // A frame write for the tree it left is still on the books when the
    // report of it arriving comes in.
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, frame);
    assert_eq!(
        reactor.resolve_native_space(wsid, Some(space2)),
        Some(space2),
        "the arrival rift itself caused was overruled by a write for the tree the window left"
    );

    crate::sys::display_churn::set_since_windows_last_moved(None);
    sa::set_available(false);
}

/// Deleting a desktop with the keybind must not rewrite the desktop landed on.
///
/// From the snapshot a destroy looks like a replacement, so the spaces actor
/// emits a remap from the destroyed desktop onto the one now shown -- which, for
/// a destroy, is a desktop that already had its own tree. Applying it
/// overwrote that tree. A first fix refused remaps onto any desktop listed
/// before, which the churn battery showed also refuses genuine replacements
/// (macOS lists one a snapshot before it shows it); rift instead declines the
/// remap only for a desktop it destroyed itself.
#[test]
fn a_desktop_destroyed_on_command_is_not_remapped_onto_the_one_landed_on() {
    use crate::sys::scripting_addition::test_hooks as sa;
    let (mut apps, mut reactor) = test_context();
    // Aim the destroy at the desktop on screen: pointer targeting, with the
    // pointer pinned on the test screen. Left to itself the command asks the
    // live window server, which under test is the developer's own desktop --
    // one rift never laid out, so remapping it changed nothing and this passed
    // without the fix.
    reactor.config.settings.space_target = crate::common::config::SpaceCommandTarget::Pointer;
    crate::sys::window_server::set_cursor_location_override(Some(CGPoint::new(500., 500.)));
    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let landed = SpaceId::new(1);
    let doomed = SpaceId::new(2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(landed)]));
    make_active_app(
        &mut apps,
        &mut reactor,
        1,
        make_windows(3),
        Some(WindowId::new(1, 1)),
    );
    let order = |reactor: &Reactor| {
        reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(landed)
    };
    let arranged = order(&reactor);
    assert_eq!(arranged.len(), 3, "the landing desktop needs a tree to lose");

    // Over to the desktop about to be deleted, and delete it.
    reactor.handle_event(space_state_event(vec![frame], vec![Some(doomed)]));
    sa::set_available(true);
    let destroys_before = sa::space_destroys().len();
    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::DestroySpace)));
    assert_eq!(
        sa::space_destroys()[destroys_before..].last().copied(),
        Some(doomed.get()),
        "the destroy must be aimed at the desktop on screen"
    );

    // The display lands back where the windows are, and the snapshot says
    // what the spaces actor says for a destroy: remap the dead one here.
    reactor.handle_event(space_state_event_with(
        vec![frame],
        vec![Some(landed)],
        |state| {
            state.space_remaps = vec![(doomed, landed)];
        },
    ));

    assert_eq!(
        order(&reactor),
        arranged,
        "the destroyed desktop's layout was carried over the one landed on"
    );
    crate::sys::window_server::set_cursor_location_override(None);
    sa::set_available(false);
}

/// A frame the window server moved as a whole is not a resize. As a display
/// arrives, macOS moves windows to where they last were on it -- cascaded,
/// resized, partly off the display they are still on -- a beat before the
/// display change reaches rift. Read as the user dragging tile edges, those
/// frames moved the splits to x=2930 and 2988 on a 2494-wide screen, and the
/// next arrange handed a TextEdit a 115px slot (DC-44). On the merged frame
/// path a report with the button up is never a resize; one that starts a drag
/// is still not, when the frame moved as a whole.
#[test]
fn a_window_moved_as_a_whole_is_not_taken_for_a_resize() {
    for button in [MouseState::Up, MouseState::Down] {
        let (mut reactor, left, _right, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
        let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
        let before = test_layout(&mut reactor, space, screen);
        let tile = before.iter().find(|(w, _)| *w == left).unwrap().1;
        reactor.state.windows.window_mut(left).unwrap().frame_monotonic = tile;
        let relocated = CGRect::new(CGPoint::new(1300., 125.), CGSize::new(673., 439.));
        crate::sys::event::set_mouse_state_override(Some(button));
        crate::sys::window_server::set_cursor_location_override(Some(relocated.mid()));
        reactor.handle_event(Event::WindowFrameChanged(
            left,
            relocated,
            None,
            Requested(false),
            Some(button),
        ));
        crate::sys::window_server::set_cursor_location_override(None);
        crate::sys::event::set_mouse_state_override(Some(MouseState::Up));
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            before,
            "a window macOS moved as a whole was folded into the split ratios ({button:?})"
        );
    }
}

/// Nor, with no drag behind it, is it written back while the change it
/// belongs to is under way: written back at once, a window went onto the
/// other display as the external became main (DC-44's display-change half).
/// The arrange after the change lays it back; one is asked for in case none
/// follows.
#[test]
fn a_window_moved_as_a_whole_is_not_written_back_mid_change() {
    let (mut reactor, wid, _wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    let tile = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = tile;
    let before = test_layout(&mut reactor, space1, screen);
    reactor.layout_calculations.clear();
    let relocated = CGRect::new(CGPoint::new(1300., 125.), CGSize::new(673., 439.));

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        relocated,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert!(
        !reactor.layout_calculations.contains(&space1),
        "a window macOS moved as a whole was written back mid-change"
    );
    assert!(
        reactor.display_archive.rearrange_scheduled,
        "and nothing will lay it back"
    );
    assert_eq!(
        test_layout(&mut reactor, space1, screen),
        before,
        "a window macOS moved as a whole was folded into the split ratios"
    );
}

/// In the seconds after a display change the same report is an echo, and goes
/// straight back into its tile (DC-43 ahead of DC-44, as the fork had them):
/// rift's screens are the window server's again, so the write is safe, and
/// left out of its tile the window sat over its neighbour.
#[test]
fn a_relocation_right_after_a_display_change_goes_back_into_its_tile() {
    let (mut reactor, wid, _wsid, space1, _space2, _screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    let tile = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = tile;
    reactor.layout_calculations.clear();
    let relocated = CGRect::new(CGPoint::new(1300., 125.), CGSize::new(673., 439.));
    crate::sys::display_churn::set_since_windows_last_moved(Some(std::time::Duration::from_secs(
        1,
    )));

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        relocated,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));
    crate::sys::display_churn::set_since_windows_last_moved(None);

    assert!(
        reactor.layout_calculations.contains(&space1),
        "an echo after a display change was held as a relocation"
    );
    assert!(!reactor.display_archive.rearrange_scheduled);
}

/// A window shrinking back off its own fullscreen moves both edges and its
/// centre, like a relocation, but is asked about first and snaps back into
/// its slot (DC-44's "a self-fullscreen entry or exit is checked first").
#[test]
fn a_window_leaving_its_own_fullscreen_is_not_held_as_a_relocation() {
    let (mut reactor, wid, _wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = screen;
    reactor.layout_calculations.clear();
    let restored = CGRect::new(CGPoint::new(300., 200.), CGSize::new(673., 439.));

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        restored,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert!(
        reactor.layout_calculations.contains(&space1),
        "a window leaving its own fullscreen was held as a relocation"
    );
    assert!(!reactor.display_archive.rearrange_scheduled);
}

/// A move that keeps the size is a relocation when it carries the window off
/// the screen showing its desktop (DC-44). As the main display leaves, macOS
/// gives the other display the main one's place and moves every window on it
/// to match before rift hears of either, so by rift's screens, still those
/// of before, a window that never left its display lies on the departing one
/// (`display_churn_abuse`, ChatGPT at 3856 ms). Upstream wrote it back to its
/// tile at once, at coordinates about to belong to no display. It waits for
/// the snapshot its frame asked for instead, with an arrange on its way in
/// case none comes; the frame alone still moves it nowhere.
#[test]
fn a_window_carried_off_its_screen_is_not_written_back_mid_change() {
    let (mut reactor, wid, _wsid, space1, _space2, _frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    let tile = reactor.state.windows.window(wid).unwrap().frame_monotonic;
    let moved = CGRect::new(CGPoint::new(screen2.origin.x + 100., tile.origin.y), tile.size);
    reactor.layout_calculations.clear();

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert!(
        !reactor.layout_calculations.contains(&space1),
        "a window carried off its screen was written back over the relocation"
    );
    assert!(
        reactor.display_archive.rearrange_scheduled,
        "and nothing will lay it back"
    );
    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space1),
        "the frame alone moved it to the other display's desktop"
    );
}

/// The same move within its own screen is an app placing its tile, and goes
/// straight back, as upstream does; and with the record off, so does one onto
/// another screen.
#[test]
fn a_window_moved_within_its_screen_is_put_straight_back() {
    for (within, record) in [(true, true), (false, false)] {
        let (mut reactor, wid, _wsid, space1, _space2, _frame, screen2) =
            reactor_with_window_on_space1_two_displays();
        if !record {
            with_the_record_off(&mut reactor);
        }
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
        let tile = reactor.state.windows.window(wid).unwrap().frame_monotonic;
        let x = if within {
            tile.origin.x + 100.
        } else {
            screen2.origin.x + 100.
        };
        let moved = CGRect::new(CGPoint::new(x, tile.origin.y + 50.), tile.size);
        reactor.layout_calculations.clear();

        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            moved,
            None,
            Requested(false),
            Some(MouseState::Up),
        ));

        assert!(
            reactor.layout_calculations.contains(&space1),
            "the tile was not put back (within its screen: {within}, record: {record})"
        );
        assert!(!reactor.display_archive.rearrange_scheduled);
    }
}

/// A window growing to cover its screen is going fullscreen, even though both
/// of its edges move and so it looks moved as a whole. Checked the other way
/// round, the relocation branch put the tile back over the app's own
/// fullscreen (`fullscreen-across-churn` in the VM).
#[test]
fn a_window_going_fullscreen_is_not_put_back_as_a_relocation() {
    let (mut reactor, wid, _wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    let tile = CGRect::new(CGPoint::new(725., 5.), CGSize::new(710., 890.));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = tile;
    reactor.layout_calculations.clear();

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        screen,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert!(
        !reactor.layout_calculations.contains(&space1),
        "a window going fullscreen was put back into its tile"
    );
}

/// The same window dragged by one edge is still a resize: the user's native
/// drag of a tile's edge moves the split.
#[test]
fn a_window_resized_by_one_edge_is_still_a_resize() {
    let (mut reactor, left, _right, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
    let tile = test_layout(&mut reactor, space, screen)
        .into_iter()
        .find(|(w, _)| *w == left)
        .unwrap()
        .1;
    reactor.state.windows.window_mut(left).unwrap().frame_monotonic = tile;
    let wider = CGRect::new(tile.origin, CGSize::new(tile.size.width + 80., tile.size.height));
    crate::sys::event::set_mouse_state_override(Some(MouseState::Down));
    reactor.handle_event(Event::WindowFrameChanged(
        left,
        wider,
        None,
        Requested(false),
        Some(MouseState::Down),
    ));
    crate::sys::event::set_mouse_state_override(Some(MouseState::Up));

    let after = test_layout(&mut reactor, space, screen)
        .into_iter()
        .find(|(w, _)| *w == left)
        .unwrap()
        .1;
    assert!(
        after.size.width > tile.size.width + 40.,
        "the split followed the edge: {tile:?} -> {after:?}"
    );
}

/// And with no drag behind it a one-edge report is no relocation: the rule
/// above takes only a frame moved as a whole, and upstream puts the window
/// straight back in its tile.
#[test]
fn a_one_edge_report_is_not_held_as_a_relocation() {
    let (mut reactor, wid, _wsid, space1, _space2, _screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    let tile = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = tile;
    reactor.layout_calculations.clear();
    let wider = CGRect::new(CGPoint::new(0., 0.), CGSize::new(800., 900.));

    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        wider,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert!(
        reactor.layout_calculations.contains(&space1),
        "a one-edge report was held as a relocation"
    );
    assert!(!reactor.display_archive.rearrange_scheduled);
}

/// But not in the seconds after a display change, when a size report with no
/// drag behind it is an echo: a late answer to a full-width write, made
/// while a window was alone on its desktop, arrived after its neighbour came
/// back and marked it fullscreen-within-gaps over the neighbour (`commute`,
/// DC-43). The window goes back in its tile instead. On the merged frame path
/// that holds for any report with no drag behind it.
#[test]
fn a_size_report_right_after_a_display_change_is_not_a_resize() {
    let (mut reactor, left, _right, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
    let before = test_layout(&mut reactor, space, screen);
    let tile = before.iter().find(|(w, _)| *w == left).unwrap().1;
    reactor.state.windows.window_mut(left).unwrap().frame_monotonic = tile;
    let wider = CGRect::new(tile.origin, CGSize::new(tile.size.width + 80., tile.size.height));
    crate::sys::display_churn::set_since_windows_last_moved(Some(std::time::Duration::from_secs(
        1,
    )));
    reactor.layout_calculations.clear();

    reactor.handle_event(Event::WindowFrameChanged(
        left,
        wider,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));
    crate::sys::display_churn::set_since_windows_last_moved(None);

    assert_eq!(
        test_layout(&mut reactor, space, screen),
        before,
        "an echo after a display change was read as the user resizing"
    );
    assert!(
        reactor.layout_calculations.contains(&space),
        "and the window was not put back in its tile"
    );
}

/// Dropping a dragged window has to lay the space out again even when nothing
/// was swapped: layout was skipped for the window while it followed the
/// pointer, so its frame no longer matches the tree and it would otherwise be
/// left wherever the drag ended (DR-04).
#[test]
fn dropping_with_no_swap_still_arranges_the_window_back() {
    let (mut reactor, wid, _wsid, space1, _space2, frame) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    begin_test_drag(&mut reactor, wid);
    let carried = CGRect::new(
        CGPoint::new(frame.origin.x + 80., frame.origin.y + 40.),
        frame.size,
    );
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = carried;
    assert_eq!(pending_drop(&reactor), None, "nothing under it to drop onto");
    reactor.layout_calculations.clear();

    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    assert!(!reactor.is_in_drag());
    assert!(
        reactor.layout_calculations.contains(&space1),
        "a drop with nothing to swap must still arrange the space"
    );
}

/// A tile drag leaves the window off its slot. The drop's arrange skips a
/// target that matches the write still pending for the window — and the last
/// arrange's write for that very slot was still on the books — so the drop
/// wrote nothing and the window stayed where it was dropped until a later
/// sweep happened to clear the entry. Taking hold of a window clears it
/// (DR-04, `9e4cad2`).
#[test]
fn drop_after_a_drag_writes_the_slot_even_when_that_write_was_still_pending() {
    let (mut reactor, wid, wsid, space1, _space2, screen) = reactor_with_window_on_space1();
    reactor.handle_test_layout_event(crate::actor::reactor::LayoutEvent::WindowAdded(space1, wid));
    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.get_mut(&wid.pid).unwrap().handle =
        crate::actor::app::AppThreadHandle::new_for_test(app_tx);
    let slot = crate::sys::geometry::Round::round(
        &test_layout(&mut reactor, space1, screen)
            .into_iter()
            .find(|(w, _)| *w == wid)
            .map(|(_, frame)| frame)
            .expect("the window is tiled"),
    );
    // In its slot, with the write that put it there still pending.
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = slot;
    let txid = reactor.transaction_manager.generate_next_txid(wsid);
    reactor.transaction_manager.store_txid(wsid, txid, slot);
    while app_rx.try_recv().is_ok() {}

    let moved = CGRect::new(CGPoint::new(slot.origin.x + 40., slot.origin.y + 30.), slot.size);
    crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Down));
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        moved,
        Some(txid),
        crate::model::reactor::Requested(false),
        Some(crate::sys::event::MouseState::Down),
    ));
    assert!(reactor.is_dragging_window(wid), "the drag is tracked");
    crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Up));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    let written = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter_map(|(_, request)| match request {
            Request::SetWindowFrames(frames, ..) => {
                frames.into_iter().find(|(w, _)| *w == wid).map(|(_, frame)| frame)
            }
            _ => None,
        })
        .last();
    assert_eq!(
        written,
        Some(slot),
        "the drop must put the window back in its slot"
    );
}

/// A modifier resize moves the edges the press landed nearest, so the window
/// follows the cursor. Growing from the origin instead moves the right and
/// bottom edges whichever way the cursor goes, which reads as the window
/// resizing backwards.
#[test]
fn modifier_resize_moves_the_edges_the_press_landed_on() {
    use crate::actor::drag::ResizeEdges;

    let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(400., 400.));

    // Pressing the right half and dragging right widens the window in place.
    let right = ResizeEdges::from_press(frame, CGPoint::new(450., 300.));
    let grown = right.apply(frame, 50., 0.);
    assert_eq!(grown.origin.x, 100., "the left edge stays put");
    assert_eq!(grown.size.width, 450.);

    // Pressing the left half and dragging left also widens it, by moving the
    // left edge out — the opposite sign on the same gesture.
    let left = ResizeEdges::from_press(frame, CGPoint::new(150., 300.));
    let grown = left.apply(frame, -50., 0.);
    assert_eq!(grown.origin.x, 50., "the left edge follows the cursor");
    assert_eq!(grown.size.width, 450.);
    assert_eq!(grown.max().x, 500., "the right edge stays put");

    // Top-left press moves both the left and top edges.
    let corner = ResizeEdges::from_press(frame, CGPoint::new(120., 120.));
    let grown = corner.apply(frame, -10., -20.);
    assert_eq!((grown.origin.x, grown.origin.y), (90., 80.));
    assert_eq!((grown.size.width, grown.size.height), (410., 420.));

    // A fast drag past the far edge stops rather than inverting the window.
    let collapsed = left.apply(frame, 10_000., 0.);
    assert!(collapsed.size.width > 0.);
    assert_eq!(collapsed.max().x, 500., "the fixed edge is still fixed");
}

/// Self-fullscreen is a *transition* into or out of covering the screen, and
/// only the transitions are kept out of the layout. Anything else is an
/// ordinary resize, including resizing a window that already fills its screen.
#[test]
fn only_transitions_across_full_screen_are_kept_out_of_the_layout() {
    let (mut reactor, wid, _wsid, space1, _space2, frame) = reactor_with_window_on_space1();
    let arranged_after = |reactor: &mut Reactor, to: CGRect| {
        reactor.layout_calculations.clear();
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            to,
            None,
            Requested(false),
            Some(MouseState::Up),
        ));
        reactor.layout_calculations.contains(&space1)
    };
    let scaled = |factor: f64| {
        CGRect::new(
            frame.origin,
            CGSize::new(frame.size.width * factor, frame.size.height * factor),
        )
    };

    // The fixture's window starts filling the screen, so shrinking it is the
    // "leaving" transition: the stored layout is asserted again, which puts
    // the window back in its slot.
    assert!(
        arranged_after(&mut reactor, scaled(0.5)),
        "leaving full screen puts the window back in its slot"
    );

    // Neither frame covers, so this is any other move of the window.
    assert!(
        arranged_after(&mut reactor, scaled(0.75)),
        "an ordinary move is arranged as usual"
    );

    // Growing back over the whole screen is the "entering" transition: the
    // app is making itself fullscreen, and the tile must not be put back
    // over it.
    assert!(
        !arranged_after(&mut reactor, frame),
        "self-fullscreen must be left alone"
    );
}

/// The window server announces native fullscreen twice: the window leaves its
/// own space, and it arrives on the fullscreen one. When the departure lands
/// first the slot used to be read after the window had already left its tree,
/// so a window tiled on the left came back on the right.
#[test]
fn fullscreen_exit_restores_the_slot_when_the_departure_is_seen_first() {
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(left));

    let order = |reactor: &Reactor| {
        reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(user_space)
    };
    assert_eq!(order(&reactor), vec![left, right]);

    let wsid = reactor.state.windows.window(left).unwrap().info.sys_id.unwrap();

    // Departure first, arrival second — the order that lost the slot.
    // Still a window the window server knows, as it is in fullscreen: said
    // here, since the synthetic id can be a real window of this machine.
    crate::sys::window_server::set_window_suitability_override(wsid, Some(true));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    window_server_destroyed(&mut reactor, wsid, user_space, SpaceEventKind::User);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_suitability_override(wsid, None);
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);

    assert!(!has_window_in_layout(&mut reactor, user_space, frame, left));

    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);

    assert_eq!(
        order(&reactor),
        vec![left, right],
        "a window tiled on the left must come back on the left, not beside the selection"
    );
}

/// A window back from fullscreen is written, not assumed to be in place.
///
/// The arrange skips a window whose target matches its cached frame. That
/// cache is rift's own bookkeeping, and a fullscreen exit is where it comes
/// apart from reality: macOS resized the window itself, the report of that is
/// not always one rift keeps, and the cache can hold the frame rift last wrote
/// while the window covers the whole display. Every arrange after that
/// compares the right target against the stale cache, decides the window is
/// already there, and writes nothing.
///
/// Reproduced in the guest, and permanent: the tree said 61x1239, the window
/// was at 0x2550, and it survived twenty seconds at rest and every arrange in
/// them -- a window covering a perfectly good tiling, for good.
///
/// The cache and the target are deliberately made equal here, because that is
/// the only state in which the skip fires. A test that lets them differ
/// exercises the ordinary path and passes either way.
#[test]
fn a_window_back_from_fullscreen_is_written_even_if_the_cache_says_it_is_there() {
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let left = WindowId::new(1, 1);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(left));
    let wsid = reactor.state.windows.window(left).unwrap().info.sys_id.unwrap();
    let tile = test_layout(&mut reactor, user_space, frame)
        .into_iter()
        .find_map(|(window, tile)| (window == left).then_some(tile))
        .expect("the window has a tile");

    reactor.space_state.fullscreen_spaces.insert(fullscreen_space);
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert!(!has_window_in_layout(&mut reactor, user_space, frame, left));
    apps.simulate_until_quiet(&mut reactor);
    // macOS covers the display with the window, and the report of that is
    // lost: the cache still says the tile.
    reactor.state.windows.window_mut(left).unwrap().frame_monotonic = tile;
    let _ = apps.requests();

    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);
    reactor.space_state.fullscreen_spaces.remove(&fullscreen_space);

    assert!(
        frame_writes(&mut apps)
            .iter()
            .any(|(window, written)| *window == left && written.same_as(tile)),
        "the exit did not write the window into its tile, so whatever size macOS left it at \
         is final"
    );
    assert!(
        !reactor.state.windows.frame_needs_reasserting(left),
        "one write spends the mark, or every arrange would write the window"
    );
}

/// The live sequence, as recorded off a YouTube video going fullscreen in Zen
/// with the browser tiled left of an editor: the window leaves its user space,
/// arrives on a fullscreen space, the display's active space *becomes* that
/// fullscreen space, and then the whole thing runs backwards. The window is
/// announced home before the display is, so the exit itself cannot put it
/// back — the addition that follows has to.
fn fullscreen_exit_across_an_active_fullscreen_space(mode: LayoutMode) {
    let mut apps = Apps::new();
    let settings = crate::common::config::LayoutSettings {
        mode,
        ..crate::common::config::LayoutSettings::default()
    };
    let mut reactor = Reactor::new_for_test(LayoutEngine::new(
        &crate::common::config::VirtualWorkspaceSettings::default(),
        &settings,
    ));

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(left));

    let order = |reactor: &Reactor| {
        reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(user_space)
    };
    assert_eq!(order(&reactor), vec![left, right]);

    let wsid = reactor.state.windows.window(left).unwrap().info.sys_id.unwrap();

    // Going fullscreen: the window leaves its space, lands on the fullscreen
    // one, and the display follows it there.
    // Still a window the window server knows, as it is in fullscreen: said
    // here, since the synthetic id can be a real window of this machine.
    crate::sys::window_server::set_window_suitability_override(wsid, Some(true));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    window_server_destroyed(&mut reactor, wsid, user_space, SpaceEventKind::User);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_suitability_override(wsid, None);
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert!(!has_window_in_layout(&mut reactor, user_space, frame, left));

    reactor.space_state.fullscreen_spaces.insert(fullscreen_space);
    reactor.handle_event(space_state_event(vec![frame], vec![None]));
    apps.simulate_until_quiet(&mut reactor);

    // Coming back: the window leaves the fullscreen space and reappears on its
    // own while the display is still on the fullscreen space, which only then
    // goes away.
    window_server_destroyed(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);
    reactor.space_state.fullscreen_spaces.remove(&fullscreen_space);
    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    apps.simulate_until_quiet(&mut reactor);

    assert_eq!(
        order(&reactor),
        vec![left, right],
        "a window tiled on the left must come back on the left, not beside the selection"
    );
}

#[test]
fn fullscreen_exit_across_an_active_fullscreen_space_traditional() {
    fullscreen_exit_across_an_active_fullscreen_space(LayoutMode::Traditional);
}

#[test]
fn fullscreen_exit_across_an_active_fullscreen_space_bsp() {
    fullscreen_exit_across_an_active_fullscreen_space(LayoutMode::Bsp);
}

/// The same exit, with the window server's ordering-out mixed in — recorded
/// off a YouTube video in Zen. The window is ordered out while it leaves the
/// fullscreen space and only ordered back in *after* the display has reached
/// the user space. On the fork every path that ran on the arrival found the
/// window hidden and left it out, so the order-in had to put it back. Under
/// participation its slot is held from the moment it is home, ordered out or
/// not, and the ghost rule leaves a window back from fullscreen alone for the
/// moment until the order-in, so its neighbours do not jump twice. Either way
/// it must end where it was.
#[test]
fn fullscreen_exit_restores_the_slot_when_the_window_is_ordered_in_last() {
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let user_space = SpaceId::new(1);
    let fullscreen_space = SpaceId::new(0x400000000 + user_space.get());
    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(user_space)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(2), Some(left));

    let order = |reactor: &Reactor| {
        reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(user_space)
    };
    assert_eq!(order(&reactor), vec![left, right]);

    let wsid = reactor.state.windows.window(left).unwrap().info.sys_id.unwrap();

    // Still a window the window server knows, as it is in fullscreen: said
    // here, since the synthetic id can be a real window of this machine.
    crate::sys::window_server::set_window_suitability_override(wsid, Some(true));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    window_server_destroyed(&mut reactor, wsid, user_space, SpaceEventKind::User);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_suitability_override(wsid, None);
    window_server_appeared(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    assert!(!has_window_in_layout(&mut reactor, user_space, frame, left));

    reactor.space_state.fullscreen_spaces.insert(fullscreen_space);
    reactor.handle_event(space_state_event(vec![frame], vec![None]));
    apps.simulate_until_quiet(&mut reactor);

    // Leaving: ordered out, gone from the fullscreen space, back on the user
    // space, and the display follows — all while the window is still hidden.
    // An inventory taken meanwhile leaves the window out, as the app actor
    // does for an AX window without an on-screen window-server peer; the
    // window server still knows the window and calls it suitable, so the
    // omission does not retire it.
    let hidden = apps.windows.remove(&left).expect("the window is known to its app");
    crate::sys::window_server::set_window_suitability_override(wsid, Some(true));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(false));
    window_server_destroyed(&mut reactor, wsid, fullscreen_space, SpaceEventKind::Fullscreen);
    reactor.handle_event(Event::WindowServerHidden(wsid));
    window_server_appeared(&mut reactor, wsid, user_space, SpaceEventKind::User);
    reactor.space_state.fullscreen_spaces.remove(&fullscreen_space);
    // The display's snapshot lists what is on screen, which is not yet the
    // returning window.
    let right_wsid = reactor.state.windows.window(right).unwrap().info.sys_id.unwrap();
    reactor.handle_event(space_state_event_with(
        vec![frame],
        vec![Some(user_space)],
        |state| {
            state.active_window_spaces.insert(right_wsid, user_space);
        },
    ));
    apps.simulate_until_quiet(&mut reactor);
    assert!(
        reactor.state.windows.contains_window(left),
        "the window is not dead, only hidden"
    );
    crate::sys::window_server::set_visible_spaces_override(Some(vec![user_space.get()]));
    reactor.arrange_test(false, Some(user_space));
    crate::sys::window_server::set_visible_spaces_override(None);
    assert!(
        has_window_in_layout(&mut reactor, user_space, frame, left),
        "a window back from fullscreen keeps its slot while it waits to be ordered in"
    );

    // Then the window server orders it in.
    apps.windows.insert(left, hidden);
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    crate::sys::window_server::set_window_suitability_override(wsid, None);
    reactor.handle_event(Event::WindowServerUnhidden(wsid));
    apps.simulate_until_quiet(&mut reactor);

    assert_eq!(
        order(&reactor),
        vec![left, right],
        "the order-in is the last event about the window; it must put it back where it was"
    );
}

/// Switching desktops orders the arriving desktop's windows in before rift
/// hears that the display changed, so the desktop being left still counts as
/// active. On the fork a window tiled on the arriving desktop, with a slot
/// left over from the other one, matched that slot, and the order-in replayed
/// its old snapshot: recorded on the host, Chrome and its neighbour swapped
/// tiles at every `switch_to_space` (FS-05). Under participation there is no
/// snapshot to replay, and the order-in that brings a window back -- here one
/// set aside as a ghost while its desktop was shown -- resumes it in its own
/// tree, so no switch moves a tile.
#[test]
fn ordering_in_a_window_on_another_desktop_leaves_its_tiles_alone() {
    use crate::sys::window_server::{
        set_visible_spaces_override, set_window_ordered_in_override, set_window_spaces_override,
    };
    let (mut apps, mut reactor) = test_context();

    let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let home = SpaceId::new(1);
    let other = SpaceId::new(2);
    let left = WindowId::new(1, 1);

    reactor.handle_event(space_state_event(vec![frame], vec![Some(other)]));
    reactor.handle_event(space_state_event(vec![frame], vec![Some(home)]));
    make_active_app(&mut apps, &mut reactor, 1, make_windows(3), Some(left));
    let wsid = reactor.state.windows.window(left).unwrap().info.sys_id.unwrap();
    let before = test_layout(&mut reactor, home, frame);
    let order = |reactor: &Reactor| {
        reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(home)
    };
    let tree_before = order(&reactor);

    set_window_spaces_override(wsid, Some(vec![home.get()]));
    for _ in 0..3 {
        // Ordered out while its desktop is shown: set aside as a ghost.
        set_window_ordered_in_override(wsid, Some(false));
        set_visible_spaces_override(Some(vec![home.get()]));
        reactor.arrange_test(false, None);
        apps.simulate_until_quiet(&mut reactor);
        assert!(!has_window_in_layout(&mut reactor, home, frame, left));

        // Away to the other desktop: the home desktop's windows are ordered out.
        set_visible_spaces_override(Some(vec![other.get()]));
        reactor.handle_event(space_state_event(vec![frame], vec![Some(other)]));
        apps.simulate_until_quiet(&mut reactor);

        // Back home: the window server orders the home desktop's windows in
        // while rift still has the other one showing.
        set_window_ordered_in_override(wsid, Some(true));
        reactor.handle_event(Event::WindowServerUnhidden(wsid));
        assert_eq!(
            order(&reactor),
            tree_before,
            "a window ordered in on its own desktop stays in its own tree"
        );
        assert!(
            !reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(other)
                .contains(&left),
            "and gets no leaf on the desktop being left"
        );
        set_visible_spaces_override(Some(vec![home.get()]));
        reactor.handle_event(space_state_event(vec![frame], vec![Some(home)]));
        apps.simulate_until_quiet(&mut reactor);

        assert_eq!(
            test_layout(&mut reactor, home, frame),
            before,
            "switching to a desktop must not rearrange its tiles"
        );
    }
    set_visible_spaces_override(None);
    set_window_ordered_in_override(wsid, None);
    set_window_spaces_override(wsid, None);
}

/// During a modifier (alt-drag) resize rift writes the window's frame from
/// the pointer, and the app echoes each write with the button down. Those
/// echoes are not the user dragging the window: holding it on their account
/// left it out of every arrange while its neighbours followed the pointer.
/// On the merged model the resize is a drag session of its own, and an echo
/// neither turns it into a native drag nor ends it; the release does.
#[test]
fn modifier_drag_echoes_do_not_hold_the_window() {
    let (mut reactor, wid, wsid, space1, _space2, initial_frame, _screen2) =
        reactor_with_window_on_space1_two_displays();
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space1, wid));

    let at = CGPoint::new(
        initial_frame.origin.x + initial_frame.size.width - 5.0,
        initial_frame.origin.y + initial_frame.size.height / 2.0,
    );
    reactor.handle_event(Event::ModifierMouseDown {
        button: crate::actor::drag::MouseButton::Right,
        point: at,
        action: crate::common::config::MouseDragAction::Resize,
        window: Some(wsid),
    });
    reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
        point: CGPoint::new(at.x - 40.0, at.y),
    }));

    let mut echoed = initial_frame;
    echoed.size.width -= 40.0;
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        echoed,
        Some(txid),
        Requested(false),
        Some(crate::sys::event::MouseState::Down),
    ));

    assert!(
        matches!(
            reactor.drag_manager.actor.kind(),
            Some(crate::actor::drag::DragKind::ModifierResize(_))
        ),
        "an echo of rift's own resize is not the user dragging the window"
    );
    assert!(reactor.is_dragging_window(wid));

    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Right));
    assert!(!reactor.is_in_drag(), "the modifier drag ends with the button");
}

/// The window server hands a dragged window to the display under the pointer
/// before the app reports the first frame with the button down. Acting on the
/// space change re-tiled the window on the other display mid-drag: it has to
/// wait for the drop (DR-09).
#[test]
fn window_that_changes_space_with_the_button_down_is_held_until_the_drop() {
    let (mut reactor, wid, wsid, space1, space2, _initial_frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));

    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![space2.get()]));
    crate::sys::window_server::set_space_window_list_for_space_override(space1.get(), Some(vec![]));
    crate::sys::window_server::set_space_window_list_for_space_override(
        space2.get(),
        Some(vec![wsid.as_u32()]),
    );
    crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Down));

    reactor.handle_event(space_state_event_with(
        vec![screen1, screen2],
        vec![Some(space1), Some(space2)],
        |state| state.membership_complete = true,
    ));

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space1),
        "a window in the user's hand keeps its tree until the drop"
    );
    assert!(
        reactor.is_dragging_window(wid),
        "the window is held for the drag"
    );

    // The button comes up without the app ever having reported the drag:
    // the window is where the window server has it.
    crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Up));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    crate::sys::event::set_mouse_state_override(None);
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    crate::sys::window_server::set_space_window_list_for_space_override(space1.get(), None);
    crate::sys::window_server::set_space_window_list_for_space_override(space2.get(), None);

    assert!(!reactor.is_in_drag());
    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(space2),
        "the drop settles the window where the window server has it"
    );
}

#[cfg(feature = "pending-port")]
fn simulate_login_screen_refresh(apps: &mut Apps, reactor: &mut Reactor, pid: pid_t) {
    for request in apps.requests() {
        match request {
            Request::RefreshWindowInventory(_) => {
                reactor.discover_test_windows(pid, vec![], vec![])
            }
            request => {
                for event in apps.simulate_events_for_requests(vec![request]) {
                    reactor.handle_event(event);
                }
            }
        }
    }
    apps.simulate_until_quiet(reactor);
}

/// An app too busy to answer `windows()` — which a display change makes every
/// app at once — used to be dropped from the refresh queue outright, leaving
/// rift's idea of its windows stale and the next layout restore matching a
/// saved tree against windows it had lost track of.
#[test]
fn a_failed_window_inventory_is_queued_again() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let pid = 92;
    let (app_tx, mut app_rx) = actor::channel();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.busy-app".into()),
            localized_name: Some("Busy App".into()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    reactor.request_window_inventory(pid);
    let (_, Request::RefreshWindowInventory(token)) =
        app_rx.try_recv().expect("the inventory should be requested")
    else {
        panic!("expected a window inventory request");
    };

    // The app answers that it could not enumerate its windows.
    reactor.handle_event(Event::WindowsDiscovered {
        pid,
        token,
        successful: false,
        new: Vec::new(),
        known_visible: Vec::new(),
    });

    assert!(
        !reactor.window_inventory_manager.in_flight.contains_key(&pid),
        "the failed request is no longer in flight"
    );
    assert!(
        reactor.window_inventory_manager.pending.contains(&pid),
        "the app is queued to be asked again"
    );
    assert!(
        app_rx.try_recv().is_err(),
        "an app too busy to answer is not asked again in the same breath"
    );

    // The sweep that follows the churn is what gets an answer.
    reactor.request_window_inventories();
    assert!(
        matches!(app_rx.try_recv(), Ok((_, Request::RefreshWindowInventory(_)))),
        "the next sweep asks the app again"
    );
    assert!(
        !reactor.window_inventory_manager.pending.contains(&pid),
        "and it leaves the queue once asked"
    );
}

/// A disappearance report for a window the window server still has on that
/// desktop, drawn, is not a disappearance. Found in the VM after a return:
/// aftercare sent a window home, the window server reported it leaving the
/// desktop it had just arrived on while answering, in the same instant, that
/// it was on that desktop and ordered in -- and the report took it out of the
/// tree and parked it as hidden. It stayed on screen, in no tree and not
/// floating: the tile key did nothing for it.
#[test]
fn a_window_still_on_the_desktop_it_was_reported_leaving_stays_tiled() {
    use crate::sys::window_server::set_window_spaces_override;
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    let wid = WindowId::new(1, 1);

    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let wsid = reactor.test_window_server_id(wid);
    assert!(has_window_in_layout(&mut reactor, space, screen, wid));

    set_window_spaces_override(wsid, Some(vec![space.get()]));
    crate::sys::window_server::set_window_ordered_in_override(wsid, Some(true));
    reactor.handle_event(Event::WindowServerDestroyed(wsid, space, SpaceEventKind::User));
    crate::sys::window_server::set_window_ordered_in_override(wsid, None);
    set_window_spaces_override(wsid, None);

    assert!(
        has_window_in_layout(&mut reactor, space, screen, wid),
        "a window still on the desktop, drawn, was taken out of its tree"
    );
}

/// Two tiled windows side by side on one space, in the given layout mode.
/// Returns the reactor, the two windows, the space and the second window's frame.
fn reactor_with_two_tiled_windows(
    mode: LayoutMode,
) -> (Reactor, WindowId, WindowId, SpaceId, CGRect) {
    let settings = crate::common::config::LayoutSettings {
        mode,
        ..crate::common::config::LayoutSettings::default()
    };
    let mut reactor = Reactor::new_for_test(LayoutEngine::new(
        &crate::common::config::VirtualWorkspaceSettings::default(),
        &settings,
    ));
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.add_test_app(1);
    let workspace = reactor.test_workspace(space, 0);

    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);
    let left_frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    let right_frame = CGRect::new(CGPoint::new(720., 0.), CGSize::new(720., 900.));
    for (wid, wsid, frame) in [(left, 101, left_frame), (right, 102, right_frame)] {
        reactor.add_test_window(wid, WindowServerId::new(wsid), Some(space), frame);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wid));
    }
    (reactor, left, right, space, right_frame)
}

/// Starts a title-bar drag of `window` from where it is, as the frame report
/// that tells rift of one does.
fn begin_test_drag(reactor: &mut Reactor, window: WindowId) {
    let state = reactor.state.windows.window(window).unwrap();
    let (frame, server_id) = (state.frame_monotonic, state.info.sys_id);
    let space = reactor
        .assigned_space_for_window_id(window)
        .or_else(|| reactor.best_space_for_window(&frame, server_id));
    reactor.begin_native_drag(window, frame, frame, space, space);
}

/// The pointer of the drag in flight moves to `point`.
fn drag_pointer_to(reactor: &mut Reactor, point: CGPoint) {
    reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion { point }));
}

/// The drop pending: the dragged window and the validated target.
fn pending_drop(reactor: &Reactor) -> Option<(WindowId, WindowId)> {
    let source = reactor.drag_manager.actor.source()?;
    let target = reactor.drag_manager.actor.target()?;
    Some((source.window, target.intent.window))
}

/// What a drop of `dragged` with the pointer at `point` would do, from a
/// fresh drag.
fn drop_action_at(
    reactor: &mut Reactor,
    dragged: WindowId,
    point: CGPoint,
) -> Option<crate::layout_engine::WindowDropAction> {
    reactor.handle_event(Event::DragCancel);
    begin_test_drag(reactor, dragged);
    drag_pointer_to(reactor, point);
    reactor.drag_manager.actor.target().map(|target| target.intent.action)
}

/// Turns the glass drop overlay on, with a sender for it to be aimed through.
fn with_drop_overlay(
    reactor: &mut Reactor,
) -> crate::actor::Receiver<crate::actor::drop_overlay::Event> {
    let (tx, rx) = crate::actor::channel();
    reactor.communication_manager.drop_overlay_tx = Some(tx);
    reactor.config.settings.ui.drop_overlay.enabled = true;
    rx
}

#[test]
fn drag_swap_candidates_are_only_windows_in_the_layout() {
    let (mut reactor, dragged, tiled, space, frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);

    // Tracked on the space but never given a workspace or a place in the
    // layout, the way an app's popups and utility windows are. A window
    // without an assignment counts as being in the active workspace, which
    // used to be enough to make it a drop target.
    let unassigned = WindowId::new(1, 3);
    reactor.add_test_window(unassigned, WindowServerId::new(103), Some(space), frame);
    assert!(
        reactor.layout_manager.layout_engine.workspaces().is_window_in_active_workspace(
            &reactor.state.windows,
            space,
            unassigned
        )
    );

    // Never admitted to the layout at all.
    let unmanaged = WindowId::new(1, 4);
    reactor.add_test_window_with_manageability(
        unmanaged,
        WindowServerId::new(104),
        Some(space),
        frame,
        false,
    );

    let candidates: Vec<_> = reactor
        .drag_scene(dragged, space)
        .targets
        .into_iter()
        .map(|target| target.window)
        .collect();
    assert_eq!(candidates, vec![tiled]);
}

#[test]
fn drop_action_only_promises_a_split_the_layout_can_make() {
    use crate::layout_engine::WindowDropAction;

    // A point well inside the target's top edge triangle splits it.
    let (mut reactor, dragged, _target, _space, frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let near_top_edge = CGPoint::new(frame.mid().x, frame.origin.y + 10.);
    assert_eq!(
        drop_action_at(&mut reactor, dragged, near_top_edge),
        Some(WindowDropAction::Insert(Direction::Up))
    );
    assert_eq!(
        drop_action_at(&mut reactor, dragged, frame.mid()),
        Some(WindowDropAction::Swap)
    );

    // Where the split would leave the windows as they are -- the left one put
    // back on the right one's left -- the drop swaps, and the preview has to
    // say so rather than draw a half (upstream's same-slot rule).
    for mode in [LayoutMode::Bsp, LayoutMode::Traditional] {
        let (mut reactor, dragged, _target, _space, frame) = reactor_with_two_tiled_windows(mode);
        let near_left_edge = CGPoint::new(frame.origin.x + 10., frame.mid().y);
        assert_eq!(
            drop_action_at(&mut reactor, dragged, near_left_edge),
            Some(WindowDropAction::Swap),
            "{mode:?}"
        );
    }
}

#[test]
fn drop_action_needs_both_windows_in_the_layout() {
    let (mut reactor, dragged, target, space, frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let stray = WindowId::new(1, 3);
    reactor.add_test_window(stray, WindowServerId::new(103), Some(space), frame);

    // The stray lies over the target: the pointer finds the target, never it.
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, frame.mid());
    assert_eq!(pending_drop(&reactor), Some((dragged, target)));
    reactor.handle_event(Event::DragCancel);

    // Nor does a window outside the layout drop onto a tile.
    begin_test_drag(&mut reactor, stray);
    drag_pointer_to(&mut reactor, frame.mid());
    assert_eq!(pending_drop(&reactor), None);
}

/// A window dragged onto another display, with a tiled window under the
/// pointer there: the overlay previews the split on the target display, and
/// the drop performs it — the dragged window leaves its origin tree and is
/// inserted beside the target (DR-06).
#[test]
fn cross_display_drag_previews_and_splits_the_target_under_the_pointer() {
    use crate::layout_engine::WindowDropAction;
    // A tree layout on both displays, so the target's side can split.
    let settings = crate::common::config::LayoutSettings {
        mode: LayoutMode::Bsp,
        ..crate::common::config::LayoutSettings::default()
    };
    let mut reactor = Reactor::new_for_test(LayoutEngine::new(
        &crate::common::config::VirtualWorkspaceSettings::default(),
        &settings,
    ));
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let screen2 = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let initial_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![screen1, screen2], vec![
        Some(space1),
        Some(space2),
    ]));
    reactor.add_test_app(1);
    let _overlay = with_drop_overlay(&mut reactor);

    let dragged = WindowId::new(1, 1);
    reactor.add_test_window(dragged, WindowServerId::new(121), Some(space1), initial_frame);
    let space1_workspace = reactor.test_workspace(space1, 0);
    assert!(reactor.assign_test_window_to_workspace(space1, dragged, space1_workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, dragged));

    // A tiled window on the second display, filling it.
    let target = WindowId::new(1, 2);
    let target_frame = screen2;
    reactor.add_test_window(target, WindowServerId::new(122), Some(space2), target_frame);
    let space2_workspace = reactor.test_workspace(space2, 0);
    assert!(reactor.assign_test_window_to_workspace(space2, target, space2_workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space2, target));

    begin_test_drag(&mut reactor, dragged);
    // Pointer near the target's left edge on display 2: the overlay
    // promises the split.
    let cursor = CGPoint::new(target_frame.origin.x + 20., target_frame.mid().y);
    drag_pointer_to(&mut reactor, cursor);
    assert_eq!(pending_drop(&reactor), Some((dragged, target)));
    assert!(
        reactor.drop_overlay_shown(),
        "an edge drop on another display's window is previewed"
    );
    // The next samples must not make the preview blink.
    for _ in 0..3 {
        drag_pointer_to(&mut reactor, cursor);
        assert_eq!(
            pending_drop(&reactor),
            Some((dragged, target)),
            "the pending drop survives consecutive samples"
        );
        assert!(reactor.drop_overlay_shown());
    }
    assert_eq!(
        reactor.drag_manager.actor.target().unwrap().intent.action,
        WindowDropAction::Insert(Direction::Left)
    );

    // The middle of the target is not dead across displays: a swap between
    // two trees does not exist, so every point over the target is an edge
    // zone and the overlay never blinks out mid-window.
    drag_pointer_to(&mut reactor, target_frame.mid());
    assert!(matches!(
        reactor.drag_manager.actor.target().unwrap().intent.action,
        WindowDropAction::Insert(_)
    ));
    assert!(
        reactor.drop_overlay_shown(),
        "the overlay stays up over the middle of a cross-display target"
    );

    // On the left edge the drop performs the promised split.
    drag_pointer_to(&mut reactor, cursor);
    assert!(reactor.drop_overlay_shown());
    crate::sys::window_server::set_cursor_location_override(Some(cursor));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    crate::sys::window_server::set_cursor_location_override(None);

    let engine = &reactor.layout_manager.layout_engine;
    assert!(
        engine.tiled_windows_at(space2).contains(&dragged),
        "the dragged window is tiled beside the target"
    );
    assert!(engine.tiled_windows_at(space2).contains(&target));
    assert!(
        !engine.tiled_windows_at(space1).contains(&dragged),
        "the dragged window left its origin tree"
    );
    assert_eq!(reactor.assigned_space_for_window_id(dragged), Some(space2));
    assert!(!reactor.drop_overlay_shown());
}

/// A drag crossing a display seam makes the window server emit a space
/// snapshot per flip, and each one used to answer with a full every-app AX
/// census — ~11 discovery sweeps a second for the whole drag. The sweep is
/// deferred while a drag is in flight and flushed once, at the drop (DR-14).
#[test]
fn discovery_sweeps_are_deferred_while_a_drag_is_in_flight() {
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

    let pid: pid_t = 71;
    let (app_tx, mut app_rx) = crate::actor::channel();
    reactor.app_manager.apps.insert(pid, AppState {
        info: AppInfo {
            bundle_id: Some("com.test.sweep".to_string()),
            localized_name: Some("Sweep".to_string()),
        },
        handle: AppThreadHandle::new_for_test(app_tx),
    });

    let wid = WindowId::new(pid, 1);
    let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    reactor.add_test_window(wid, WindowServerId::new(711), Some(space), frame);
    while app_rx.try_recv().is_ok() {}

    // No drag: a sweep goes out immediately.
    reactor.request_window_inventories();
    assert!(
        matches!(app_rx.try_recv(), Ok((_, Request::RefreshWindowInventory(_)))),
        "with no drag in flight the sweep is immediate"
    );
    // One inventory is in flight per app until it is answered, and nothing
    // answers here: retire it so the post-drop sweep is not merely queued
    // behind it.
    reactor.forget_window_inventory(pid);

    begin_test_drag(&mut reactor, wid);
    reactor.request_window_inventories();
    reactor.request_window_inventories();
    assert!(
        app_rx.try_recv().is_err(),
        "sweeps are deferred while the drag is in flight"
    );

    crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Up));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    crate::sys::event::set_mouse_state_override(None);
    let mut sweeps = std::iter::from_fn(|| app_rx.try_recv().ok())
        .filter(|(_, request)| matches!(request, Request::RefreshWindowInventory(_)));
    assert!(
        sweeps.next().is_some(),
        "the drop flushes the one sweep that is owed"
    );
    assert!(
        sweeps.next().is_none(),
        "deferred sweeps collapse into a single census"
    );
}

#[test]
fn drop_overlay_is_taken_down_when_the_drag_ends_without_a_drop() {
    let (mut reactor, dragged, target, _space, frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let mut overlay = with_drop_overlay(&mut reactor);
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, CGPoint::new(frame.origin.x + 10., frame.mid().y));
    assert_eq!(pending_drop(&reactor), Some((dragged, target)));
    assert!(reactor.drop_overlay_shown());

    // The target going away ends the pending drop inside a path that knows
    // nothing about the overlay; the overlay still has to come down.
    reactor.handle_event(Event::WindowDestroyed(target));
    assert_eq!(pending_drop(&reactor), None);
    assert!(!reactor.drop_overlay_shown());
    let last = std::iter::from_fn(|| overlay.try_recv().ok()).last();
    assert!(matches!(
        last,
        Some((_, crate::actor::drop_overlay::Event::Hide))
    ));
}

/// Dragging a window's edge or corner resizes it, and leaves the pointer
/// sitting over whichever neighbour the edge is being pushed into. To
/// everything downstream that is indistinguishable from carrying the window
/// there to split with it, so the overlay came up over the window being
/// resized and promised a drop nobody asked for. A move keeps the window's
/// size; a resize does not (UI-02).
#[test]
fn a_resize_is_not_a_drop_and_raises_no_overlay() {
    let (mut reactor, dragged, target, space, _frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let _overlay = with_drop_overlay(&mut reactor);
    let frame = reactor.state.windows.window(dragged).unwrap().frame_monotonic;
    let target_frame = reactor.state.windows.window(target).unwrap().frame_monotonic;
    // Near the target's left edge: inside one tree the middle of a window is a
    // swap, which previews the swap, so a control case aimed there would pass
    // for a reactor that never draws an overlay at all.
    let cursor = CGPoint::new(target_frame.origin.x + 12., target_frame.mid().y);

    // First the control: carried there at its own size, this is an ordinary
    // move and the overlay comes up. Without it the rest proves nothing.
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, cursor);
    assert!(
        reactor.drop_overlay_shown(),
        "a move onto a target's edge promises a drop"
    );
    reactor.handle_event(Event::DragCancel);
    assert!(!reactor.drop_overlay_shown());

    // Now the same pointer, reached by widening rather than by moving.
    let widened = CGRect::new(
        frame.origin,
        CGSize::new(frame.size.width + 220., frame.size.height),
    );
    reactor.begin_native_drag(dragged, frame, widened, Some(space), Some(space));
    drag_pointer_to(&mut reactor, cursor);
    assert!(
        !reactor.drop_overlay_shown(),
        "resizing into a neighbour must not promise a drop onto it"
    );
    assert_eq!(pending_drop(&reactor), None, "and must not leave a drop pending");
    // Nor a rift-driven resize.
    reactor.handle_event(Event::DragCancel);
    reactor.handle_event(Event::EdgeMouseDown {
        window: reactor.test_window_server_id(dragged),
        point: CGPoint::new(frame.max().x, frame.mid().y),
        horizontal: Some(false),
        vertical: None,
    });
    drag_pointer_to(&mut reactor, cursor);
    assert!(!reactor.drop_overlay_shown());
    assert_eq!(pending_drop(&reactor), None);
}

#[test]
fn drop_overlay_stays_while_the_drop_is_still_pending() {
    let (mut reactor, dragged, target, _space, frame) =
        reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let _overlay = with_drop_overlay(&mut reactor);
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, CGPoint::new(frame.origin.x + 10., frame.mid().y));
    assert!(reactor.drop_overlay_shown());

    // An unrelated event must not take it down.
    reactor.handle_event(Event::WindowTitleChanged(target, "renamed".into()));
    assert_eq!(pending_drop(&reactor), Some((dragged, target)));
    assert!(reactor.drop_overlay_shown());
}

/// Two tiled windows, one above the other, with a title-bar drag open on the
/// top one and the drop overlay on. Returns the reactor, the two windows, the
/// space and the bottom window's frame.
fn reactor_dragging_top_of_two_stacked_windows() -> (Reactor, WindowId, WindowId, SpaceId, CGRect) {
    let (mut reactor, top, bottom, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let top_frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 450.));
    let bottom_frame = CGRect::new(CGPoint::new(0., 450.), CGSize::new(1440., 450.));
    reactor.state.windows.window_mut(top).unwrap().frame_monotonic = top_frame;
    reactor.state.windows.window_mut(bottom).unwrap().frame_monotonic = bottom_frame;
    // Off by default; these tests are about when it is shown. The receiver
    // is dropped: what is sent is not what these look at.
    drop(with_drop_overlay(&mut reactor));
    begin_test_drag(&mut reactor, top);
    (reactor, top, bottom, space, bottom_frame)
}

#[test]
fn drop_target_is_the_tiled_window_under_the_pointer_regardless_of_overlap() {
    use crate::layout_engine::WindowDropAction;
    let (mut reactor, top, bottom, _space, bottom_frame) =
        reactor_dragging_top_of_two_stacked_windows();

    // The pointer is on the bottom window's lower edge, with the full-width
    // dragged window hanging mostly off the left of the screen: almost no
    // overlap, which used to mean no target and no overlay.
    let cursor = CGPoint::new(bottom_frame.mid().x, bottom_frame.max().y - 20.);
    let dragged_frame = CGRect::new(CGPoint::new(-1300., 430.), CGSize::new(1440., 450.));
    reactor.state.windows.window_mut(top).unwrap().frame_monotonic = dragged_frame;
    drag_pointer_to(&mut reactor, cursor);

    assert_eq!(pending_drop(&reactor), Some((top, bottom)));
    assert!(reactor.drop_overlay_shown());
    assert_eq!(
        reactor.drag_manager.actor.target().unwrap().intent.action,
        WindowDropAction::Insert(Direction::Down)
    );
}

/// A stack gives every member the container's whole rect and shows one of
/// them at a time, so trading two of them leaves the screen exactly as it
/// was. The pointer, being over all of them at once, always found one to
/// swap with: the overlay drew a screen-sized promise for the length of the
/// drag and the drop kept none of it. Under the stack layout that is every
/// other window on the space, so the drag now finds nothing at all (DR-03).
#[test]
fn a_stack_member_is_not_a_drop_target() {
    let (mut reactor, dragged, other, space, _) = reactor_with_two_tiled_windows(LayoutMode::Stack);
    let whole = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    for wid in [dragged, other] {
        reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = whole;
    }
    let _overlay = with_drop_overlay(&mut reactor);

    assert!(
        reactor
            .layout_manager
            .layout_engine
            .stack_members_taking_part(space, dragged)
            .contains(&other),
        "the stack layout keeps every window on the space in one stack"
    );
    assert!(
        reactor.drag_scene(dragged, space).targets.is_empty(),
        "a stack sibling is nothing to swap with"
    );

    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, whole.mid());
    assert_eq!(pending_drop(&reactor), None);
    assert!(
        !reactor.drop_overlay_shown(),
        "no overlay where the drop would rearrange nothing"
    );

    // Windows that merely sit side by side are not in a stack, and dropping
    // one on the other still means something.
    let (tiled, left, right, bsp_space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    assert!(
        !tiled
            .layout_manager
            .layout_engine
            .stack_members_taking_part(bsp_space, left)
            .contains(&right)
    );
}

#[test]
fn no_drop_target_while_the_pointer_is_over_the_dragged_windows_own_slot() {
    let (mut reactor, top, bottom, _space, bottom_frame) =
        reactor_dragging_top_of_two_stacked_windows();

    // Nudged down so it overlaps the bottom window heavily, but the pointer
    // is still in the top slot: that is not a drop on anything.
    let cursor = CGPoint::new(720., 100.);
    let dragged_frame = CGRect::new(CGPoint::new(0., 300.), CGSize::new(1440., 450.));
    assert!(dragged_frame.intersection(&bottom_frame).size.height > 250.);
    reactor.state.windows.window_mut(top).unwrap().frame_monotonic = dragged_frame;
    drag_pointer_to(&mut reactor, cursor);

    assert_eq!(pending_drop(&reactor), None);
    assert!(reactor.is_dragging_window(top));
    assert!(!reactor.drop_overlay_shown());
    let _ = bottom;
}

#[test]
fn leaving_the_target_clears_the_pending_drop_and_the_overlay() {
    let (mut reactor, top, bottom, _space, bottom_frame) =
        reactor_dragging_top_of_two_stacked_windows();

    drag_pointer_to(&mut reactor, bottom_frame.mid());
    assert_eq!(pending_drop(&reactor), Some((top, bottom)));
    assert!(reactor.drop_overlay_shown());

    drag_pointer_to(&mut reactor, CGPoint::new(720., 100.));
    assert_eq!(pending_drop(&reactor), None);
    assert!(reactor.is_dragging_window(top));
    assert!(!reactor.drop_overlay_shown());
}

#[test]
fn pointer_samples_during_a_drag_re_evaluate_the_drop_target() {
    let (mut reactor, top, bottom, _space, bottom_frame) =
        reactor_dragging_top_of_two_stacked_windows();
    reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
        point: bottom_frame.mid(),
    }));
    assert_eq!(pending_drop(&reactor), Some((top, bottom)));
    assert!(reactor.drop_overlay_shown());

    reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
        point: CGPoint::new(720., 100.),
    }));
    assert_eq!(pending_drop(&reactor), None);
    assert!(!reactor.drop_overlay_shown());
}

/// Pointer samples straddling a zone boundary must not flap the preview:
/// the shown action follows the pointer into a new zone only after it has
/// stayed there for a beat (DR-06, `ZONE_DWELL`).
#[test]
fn zone_boundary_wobble_does_not_flap_the_preview() {
    use crate::layout_engine::WindowDropAction;
    let (mut reactor, top, bottom, space, bottom_frame) =
        reactor_dragging_top_of_two_stacked_windows();

    // Firmly in the bottom window's lower edge zone.
    let edge = CGPoint::new(bottom_frame.mid().x, bottom_frame.max().y - 20.);
    drag_pointer_to(&mut reactor, edge);
    assert_eq!(pending_drop(&reactor), Some((top, bottom)));
    assert_eq!(
        reactor.drag_manager.actor.target().map(|t| t.intent.action),
        Some(WindowDropAction::Insert(Direction::Down))
    );

    // A sample on the other side of the boundary (the centre, which swaps)
    // arrives an instant later: the preview must not follow it yet.
    let mid = bottom_frame.mid();
    drag_pointer_to(&mut reactor, mid);
    assert_eq!(
        reactor.drag_manager.actor.target().map(|t| t.intent.action),
        Some(WindowDropAction::Insert(Direction::Down)),
        "a single sample across the boundary must not move the preview"
    );

    // And the drop performs what the overlay shows, not the raw zone under
    // the wobbling pointer.
    crate::sys::window_server::set_cursor_location_override(Some(mid));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    crate::sys::window_server::set_cursor_location_override(None);
    let tiled = reactor.layout_manager.layout_engine.tiled_windows_at(space);
    assert!(tiled.contains(&top));
    assert!(tiled.contains(&bottom));
}

#[test]
fn split_preview_is_where_the_window_lands_not_half_of_the_target() {
    let (reactor, left, right, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
    let preview = |target: WindowId, direction: Direction| {
        reactor
            .layout_manager
            .layout_engine
            .drop_preview_frame(
                space,
                right,
                target,
                crate::layout_engine::WindowDropAction::Insert(direction),
                screen,
                None,
                &reactor.config.settings.ui.stack_line,
            )
            .map(|preview| preview.frame)
    };

    // Dropping the right window on the left one's right edge yields the
    // layout it started from: the preview must be the right half of the
    // screen, which is where the window already is — not the right half of
    // the left window.
    let same_place = preview(left, Direction::Right).expect("bsp can split");
    assert!(
        same_place.origin.x >= screen.mid().x - 1.0 && same_place.size.width > 600.,
        "expected the right half of the screen, got {same_place:?}"
    );

    // Dropping it below the left window instead splits the whole screen
    // top/bottom: full width, bottom half.
    let below = preview(left, Direction::Down).expect("bsp can split");
    assert!(below.size.width > 1200., "full width, got {below:?}");
    assert!(
        below.origin.y >= screen.mid().y - 1.0,
        "bottom half, got {below:?}"
    );

    // The simulation must not have touched the real tree.
    let tiled = reactor.layout_manager.layout_engine.tiled_windows_at(space);
    assert!(tiled.contains(&left));
    assert!(tiled.contains(&right));
}

#[test]
fn a_drop_on_a_target_lands_in_the_targets_space_however_the_window_hangs_over() {
    // Two displays stacked vertically, each with its own space.
    let mut reactor = Reactor::new_for_test(LayoutEngine::new(
        &crate::common::config::VirtualWorkspaceSettings::default(),
        &crate::common::config::LayoutSettings {
            mode: LayoutMode::Bsp,
            ..crate::common::config::LayoutSettings::default()
        },
    ));
    let top = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let bottom = CGRect::new(CGPoint::new(0., 900.), CGSize::new(1440., 900.));
    let (space1, space2) = (SpaceId::new(1), SpaceId::new(2));
    reactor.handle_event(space_state_event(vec![top, bottom], vec![
        Some(space1),
        Some(space2),
    ]));
    reactor.add_test_app(1);
    let workspace = reactor.test_workspace(space1, 0);
    let _ = reactor.test_workspace_ids(space2);

    let left = WindowId::new(1, 1);
    let dragged = WindowId::new(1, 2);
    let left_frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    let right_frame = CGRect::new(CGPoint::new(720., 0.), CGSize::new(720., 900.));
    for (wid, wsid, frame) in [(left, 101, left_frame), (dragged, 102, right_frame)] {
        reactor.add_test_window(wid, WindowServerId::new(wsid), Some(space1), frame);
        assert!(reactor.assign_test_window_to_workspace(space1, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    }

    // Carried by its title bar onto `left`, dropped with the frame hanging
    // low over the seam onto the lower display.
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, left_frame.mid());
    assert_eq!(pending_drop(&reactor), Some((dragged, left)));
    let hanging = CGRect::new(CGPoint::new(100., 700.), CGSize::new(720., 900.));
    reactor.state.windows.window_mut(dragged).unwrap().frame_monotonic = hanging;
    reactor.drag_manager.actor.update_native(dragged, hanging, Some(space1));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

    assert!(!reactor.is_in_drag());
    let check = |reactor: &Reactor, when: &str| {
        let engine = &reactor.layout_manager.layout_engine;
        assert!(
            engine.tiled_windows_at(space1).contains(&dragged),
            "{when}: still tiled where it was dropped"
        );
        assert!(
            !engine.tiled_windows_at(space2).contains(&dragged),
            "{when}: not moved to the display it hung over"
        );
        assert_eq!(
            reactor.assigned_space_for_window_id(dragged),
            Some(space1),
            "{when}"
        );
    };
    check(&reactor, "after the drop");

    // A beat later the window server reports what macOS did at the moment of
    // release: it handed the window to the lower display's space, and a live
    // query agrees because the arrange has not moved the frame yet. That
    // report used to win, tearing the window out of the tree it was just
    // dropped into (DR-07).
    let dragged_wsid = WindowServerId::new(102);
    crate::sys::window_server::set_window_spaces_override(dragged_wsid, Some(vec![space2.get()]));
    reactor.handle_event(Event::WindowServerAppeared(
        dragged_wsid,
        space2,
        SpaceEventKind::User,
    ));
    check(&reactor, "after the window server's stale report");
    // And the snapshot that follows lists it there too.
    crate::sys::window_server::set_space_window_list_for_space_override(
        space1.get(),
        Some(vec![101]),
    );
    crate::sys::window_server::set_space_window_list_for_space_override(
        space2.get(),
        Some(vec![dragged_wsid.as_u32()]),
    );
    reactor.handle_event(space_state_event_with(
        vec![top, bottom],
        vec![Some(space1), Some(space2)],
        |state| state.membership_complete = true,
    ));
    for space in [space1, space2] {
        crate::sys::window_server::set_space_window_list_for_space_override(space.get(), None);
    }
    check(&reactor, "after the stale snapshot");

    // Once the frame has landed the window server agrees, and the pin lets go.
    crate::sys::window_server::set_window_spaces_override(dragged_wsid, Some(vec![space1.get()]));
    reactor.handle_event(Event::WindowServerAppeared(
        dragged_wsid,
        space1,
        SpaceEventKind::User,
    ));
    assert!(
        reactor.drag_manager.pointer_drags.drop_pin.is_none(),
        "pin released once the frame landed"
    );
    check(&reactor, "after the frame landed");
    crate::sys::window_server::set_window_spaces_override(dragged_wsid, None);
}

#[test]
fn a_drop_follows_the_tree_that_drew_the_target_not_the_window_servers_listing() {
    // 2026-10-15: a ghost tile in desktop 101's tree was listed by the window
    // server on desktop 5. Zen, dropped onto it, was filed in desktop 5's
    // tree while it stayed on 101: in no layout, so the float and tile keys
    // stopped reaching it (DR-08).
    let mut reactor = Reactor::new_for_test(LayoutEngine::new(
        &crate::common::config::VirtualWorkspaceSettings::default(),
        &crate::common::config::LayoutSettings {
            mode: LayoutMode::Bsp,
            ..crate::common::config::LayoutSettings::default()
        },
    ));
    let top = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let bottom = CGRect::new(CGPoint::new(0., 900.), CGSize::new(1440., 900.));
    let (drawn, listed) = (SpaceId::new(1), SpaceId::new(2));
    reactor.handle_event(space_state_event(vec![top, bottom], vec![
        Some(drawn),
        Some(listed),
    ]));
    reactor.add_test_app(1);
    let workspace = reactor.test_workspace(drawn, 0);
    let _ = reactor.test_workspace_ids(listed);

    let target = WindowId::new(1, 1);
    let dragged = WindowId::new(1, 2);
    let target_wsid = WindowServerId::new(101);
    let left_frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
    let right_frame = CGRect::new(CGPoint::new(720., 0.), CGSize::new(720., 900.));
    for (wid, wsid, frame) in [(target, 101, left_frame), (dragged, 102, right_frame)] {
        reactor.add_test_window(wid, WindowServerId::new(wsid), Some(drawn), frame);
        assert!(reactor.assign_test_window_to_workspace(drawn, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(drawn, wid));
    }

    // The tree drew the target's slot on the top display, but the window
    // server lists the target on the bottom display's desktop.
    crate::sys::window_server::set_window_spaces_override(target_wsid, Some(vec![listed.get()]));
    begin_test_drag(&mut reactor, dragged);
    drag_pointer_to(&mut reactor, left_frame.mid());
    assert_eq!(pending_drop(&reactor), Some((dragged, target)));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    crate::sys::window_server::set_window_spaces_override(target_wsid, None);

    assert!(!reactor.is_in_drag());
    let engine = &reactor.layout_manager.layout_engine;
    assert!(
        engine.tiled_windows_at(drawn).contains(&dragged),
        "the dropped window stays in the tree that drew the target"
    );
    assert!(
        !engine.tiled_windows_at(listed).contains(&dragged),
        "and is not filed where the window server lists the target"
    );
    assert_eq!(reactor.assigned_space_for_window_id(dragged), Some(drawn));
    // A pin naming the listed desktop would hold it there against every
    // arrange.
    assert!(
        reactor.drag_manager.pointer_drags.drop_pin.is_none_or(|pin| pin.space == drawn),
        "no pin holds the window to where the window server lists the target"
    );
}

#[test]
fn a_window_that_refuses_its_size_is_given_at_least_that_size() {
    let (mut reactor, left, right, space, _) = reactor_with_two_tiled_windows(LayoutMode::Bsp);
    let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
    let gaps = reactor.config.settings.layout.gaps.effective_for_display(None);
    let widths = |reactor: &mut Reactor| -> (f64, f64) {
        let frames: std::collections::HashMap<_, _> = reactor
            .layout_manager
            .layout_engine
            .calculate_layout(space, screen, &gaps, Default::default())
            .into_iter()
            .collect();
        (frames[&left].size.width, frames[&right].size.width)
    };
    let (l0, r0) = widths(&mut reactor);
    assert!((l0 - r0).abs() < 1.0, "starts even: {l0} vs {r0}");

    // Asked for its half, it came back a thousand wide.
    let learnt = reactor.layout_manager.layout_engine.note_observed_min_size(
        right,
        CGSize::new(r0, 900.),
        CGSize::new(1000., 900.),
    );
    assert!(learnt);
    let (l1, r1) = widths(&mut reactor);
    assert!(r1 >= 999.0, "slot grows to the refused size: {r1}");
    assert!(l1 < l0, "the neighbour gives way: {l1}");

    // Nothing new to learn from the same refusal, so no further arranges.
    assert!(!reactor.layout_manager.layout_engine.note_observed_min_size(
        right,
        CGSize::new(r1, 900.),
        CGSize::new(1000., 900.),
    ));

    // Seen at 600 wide, the minimum was wrong and comes down.
    reactor
        .layout_manager
        .layout_engine
        .relax_observed_min_size(right, CGSize::new(600., 900.));
    let (l2, r2) = widths(&mut reactor);
    assert!((l2 - r2).abs() < 1.0, "even again: {l2} vs {r2}");
}

/// A display leaves and macOS hands its desktop to the survivor, which goes
/// on showing its own. Nothing is showing the adopted desktop, so the arrange
/// pass — which only ever visited the desktop each display shows — never
/// looked at it again, and its windows kept the frames the departed display's
/// geometry gave them: off the edge of the survivor's screen, or piled on top
/// of one another, with rift still counting them tiled.
#[test]
fn a_desktop_handed_over_by_a_departed_display_is_laid_out_for_its_new_screen() {
    let laptop = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let external = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(2560., 1440.));
    let (own, adopted) = (SpaceId::new(1), SpaceId::new(2));

    let mut reactor = test_reactor();
    reactor.handle_event(space_state_event_with(
        vec![laptop, external],
        vec![Some(own), Some(adopted)],
        |state| {
            state.display_space_ids.insert("test-display-0".to_string(), vec![own]);
            state.display_space_ids.insert("test-display-1".to_string(), vec![adopted]);
        },
    ));
    reactor.add_test_app(1);

    let mut wsids = Vec::new();
    let visitors: Vec<WindowId> = (1..=2)
        .map(|idx| {
            let wid = WindowId::new(1, idx);
            let wsid = WindowServerId::new(100 + idx);
            crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![adopted.get()]));
            wsids.push(wsid);
            reactor.add_test_window(wid, wsid, Some(adopted), external);
            let workspace = reactor.test_workspace(adopted, 0);
            assert!(reactor.assign_test_window_to_workspace(adopted, wid, workspace));
            reactor.handle_test_layout_event(LayoutEvent::WindowAdded(adopted, wid));
            wid
        })
        .collect();

    let frames = |reactor: &Reactor| -> Vec<CGRect> {
        visitors
            .iter()
            .map(|wid| reactor.state.windows.window(*wid).unwrap().frame_monotonic)
            .collect()
    };
    let _ = reactor.arrange_test(false, None);

    let on_external = frames(&reactor);
    assert!(
        on_external.iter().all(|frame| frame.origin.x >= external.origin.x)
            && on_external[0] != on_external[1],
        "the fixture must tile them side by side on the external display: {on_external:?}"
    );

    // The external display goes; macOS carries its desktop over to the
    // laptop, which stays on its own.
    reactor.handle_event(space_state_event_with(vec![laptop], vec![Some(own)], |state| {
        state.display_set_changed = true;
        state.should_force_refresh_layout = true;
        state.membership_complete = true;
        state.display_space_ids.insert("test-display-0".to_string(), vec![own, adopted]);
    }));
    // Upstream writes nothing to a desktop no display shows; the laptop
    // showing it is when it is laid out, and then for the laptop's screen
    // rather than left where the departed display had its windows.
    reactor.handle_event(space_state_event_with(
        vec![laptop],
        vec![Some(adopted)],
        |state| {
            state.membership_complete = true;
            state.display_space_ids.insert("test-display-0".to_string(), vec![own, adopted]);
            for wsid in &wsids {
                state.active_window_spaces.insert(*wsid, adopted);
            }
        },
    ));

    let stranded = frames(&reactor);
    for (wid, frame) in visitors.iter().zip(&stranded) {
        assert!(
            reactor.layout_manager.layout_engine.is_window_tiled(*wid),
            "{wid:?} is still counted tiled"
        );
        assert!(
            frame.origin.x >= laptop.origin.x
                && frame.max().x <= laptop.max().x
                && frame.max().y <= laptop.max().y,
            "{wid:?} is laid out on the screen its desktop now lives on, not \
             left at {frame:?} on a display that is gone (laptop {laptop:?})"
        );
    }
    assert_ne!(
        stranded[0], stranded[1],
        "two tiled windows do not share one frame"
    );

    for wsid in wsids {
        crate::sys::window_server::set_window_spaces_override(wsid, None);
    }
}

/// An app puts a window back on a desktop its display is not showing — Safari
/// restoring its saved window on relaunch is the everyday case. rift admits
/// it, files it in that desktop's tree and counts it tiled, and then never
/// lays it out, because the arrange pass skips any desktop the engine already
/// places on a live display. The window keeps the frame the app chose, which
/// after a churn is wherever that app last sat: in the VM guest, Safari's own
/// `(2600,260,1324x856)` on a Mac whose one screen ends at x=2550, confirmed
/// against the window server rather than only rift's record.
#[test]
fn a_window_that_arrives_on_a_desktop_nobody_is_showing_is_still_laid_out() {
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let (shown, other) = (SpaceId::new(1), SpaceId::new(2));
    let owns_both = |state: &mut crate::actor::spaces::ForwardedSpaceState| {
        state.display_space_ids.insert("test-display-0".to_string(), vec![shown, other]);
    };

    let mut reactor = test_reactor();
    reactor.add_test_app(1);

    // The display shows `other` first, so the engine records it there — which
    // is what an ordinary desktop the user has visited looks like.
    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(other)],
        owns_both,
    ));
    let _ = reactor.arrange_test(false, None);
    assert_eq!(
        reactor.layout_manager.layout_engine.display_uuid_for_space(other),
        Some("test-display-0"),
        "the fixture must leave the engine placing `other` on the live display"
    );

    // The user switches away. Nothing is showing `other` now.
    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(shown)],
        owns_both,
    ));

    // The app opens its window there, at the frame it saved for itself.
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(101);
    let app_chosen = CGRect::new(CGPoint::new(2600., 260.), CGSize::new(1324., 856.));
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![other.get()]));
    reactor.add_test_window(wid, wsid, Some(other), app_chosen);
    let workspace = reactor.test_workspace(other, 0);
    assert!(reactor.assign_test_window_to_workspace(other, wid, workspace));
    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(other, wid));
    // The next visit lays it out: upstream arranges a desktop as a display
    // comes to show it, and writes nothing to one nobody shows.
    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(other)],
        owns_both,
    ));

    assert!(
        reactor.layout_manager.layout_engine.is_window_tiled(wid),
        "the fixture must leave the window in the tree; otherwise it is a float \
         and keeping its own frame is correct"
    );
    let frame = reactor.state.windows.window(wid).unwrap().frame_monotonic;
    assert!(
        frame.origin.x >= screen.origin.x
            && frame.origin.y >= screen.origin.y
            && frame.max().x <= screen.max().x
            && frame.max().y <= screen.max().y,
        "a window rift counts as tiled is left at {frame:?}, the frame its app \
         chose, off the edge of the only screen there is ({screen:?})"
    );

    crate::sys::window_server::set_window_spaces_override(wsid, None);
}

/// A window on a desktop that is not being shown cannot change desktops by
/// moving. After a display change its frame can land on the other display,
/// and a frame report read as a cross-space move pulled it into that
/// display's visible tree beside the windows really there, until discovery
/// put it back: a ghost tile for a moment.
#[test]
fn a_frame_report_for_a_window_on_a_hidden_desktop_does_not_move_it_into_the_visible_tree() {
    let mut reactor = test_reactor();
    let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let screen2 = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.));
    let space1 = SpaceId::new(1);
    let space2 = SpaceId::new(2);
    let hidden = SpaceId::new(5);
    reactor.handle_event(space_state_event_with(
        vec![screen1, screen2],
        vec![Some(space1), Some(space2)],
        move |state| {
            state
                .display_space_ids
                .insert("test-display-0".to_string(), vec![space1, hidden]);
            state.display_space_ids.insert("test-display-1".to_string(), vec![space2]);
        },
    ));
    reactor.add_test_app(1);
    let wid = WindowId::new(1, 1);
    let wsid = WindowServerId::new(121);
    // Last seen with a frame on the second display, now on the first
    // display's hidden desktop.
    let old_frame = CGRect::new(CGPoint::new(1500., 100.), CGSize::new(800., 600.));
    reactor.add_test_window(wid, wsid, Some(hidden), old_frame);
    let workspace = reactor.test_workspace(hidden, 0);
    assert!(reactor.assign_test_window_to_workspace(hidden, wid, workspace));
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![hidden.get()]));

    let new_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(800., 600.));
    reactor.handle_event(Event::WindowFrameChanged(
        wid,
        new_frame,
        None,
        Requested(false),
        Some(MouseState::Up),
    ));

    assert_eq!(
        reactor.assigned_space_for_window_id(wid),
        Some(hidden),
        "the window stays on the hidden desktop the window server has it on"
    );
    assert!(
        !reactor
            .layout_manager
            .layout_engine
            .windows_on_space_in_layout_order(space1)
            .contains(&wid),
        "it is not tiled into the visible desktop's tree"
    );
    crate::sys::window_server::set_window_spaces_override(wsid, None);
}

/// Same drag, but with the session's origin space known — the normal case.
/// The float must arrive on the other display still floating, not tiled
/// (DR-11).
#[test]
fn cross_display_drag_of_a_float_keeps_it_floating() {
    let (mut reactor, wid, _wsid, space1, space2, initial_frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    let source_workspace = reactor
        .layout_manager
        .layout_engine
        .workspaces()
        .active_workspace(space1)
        .expect("source workspace");

    reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space1, wid));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
    reactor.layout_manager.layout_engine.store_floating_position(
        source_workspace,
        wid,
        initial_frame,
    );

    let moved_frame = CGRect::new(
        CGPoint::new(screen2.origin.x + 120.0, initial_frame.origin.y),
        initial_frame.size,
    );
    reactor.begin_native_drag(wid, initial_frame, moved_frame, Some(space1), Some(space2));
    reactor.state.windows.window_mut(wid).unwrap().frame_monotonic = moved_frame;

    // The full path: the reactor resolves the drop space from where the
    // pointer lets go.
    crate::sys::window_server::set_cursor_location_override(Some(CGPoint::new(
        screen2.origin.x + 200.0,
        screen2.origin.y + 100.0,
    )));
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
    crate::sys::window_server::set_cursor_location_override(None);
    assert!(!reactor.is_in_drag());

    assert_eq!(reactor.assigned_space_for_window_id(wid), Some(space2));
    assert!(
        reactor.layout_manager.layout_engine.is_window_floating(wid),
        "a dragged float must still be floating after crossing displays"
    );
    assert!(!reactor.layout_manager.layout_engine.tiled_windows_at(space2).contains(&wid));
    assert!(!reactor.layout_manager.layout_engine.tiled_windows_at(space1).contains(&wid));
}

/// A CLI that answers "Command executed successfully" to a command that did
/// nothing sends you looking anywhere but at the scripting addition, which is
/// the one thing that would have fixed it. The three commands that need the
/// addition report why they could not run instead.
#[test]
fn space_commands_report_that_they_need_the_scripting_addition() {
    use crate::model::reactor::Command;
    use crate::sys::scripting_addition::test_hooks as sa;

    let mut reactor = test_reactor();
    sa::set_available(false);

    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::DestroySpace))
        .expect_err("destroying a space without the addition cannot succeed");
    assert!(
        error.contains("scripting addition") && error.contains("rift sa load"),
        "the message has to name the addition and the command that loads it: {error:?}"
    );
}

/// The desktop these commands act on used to be whichever one `CGSGetActiveSpace`
/// named, which is the desktop of the display owning the menu bar. Switching
/// the *other* display to an empty desktop moves neither: an empty desktop has
/// no window that could take focus. A destroy aimed at the empty desktop in
/// front of you therefore took the one you were working in. The pointer is the
/// signal that survives, and it is what the commands go by now.
#[test]
fn space_destroy_follows_the_pointer_onto_the_other_display() {
    use crate::model::reactor::Command;
    use crate::sys::scripting_addition::test_hooks as sa;

    let (mut reactor, _wid, _wsid, space1, space2, _frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    sa::set_available(true);
    assert_eq!(
        reactor.raw_command_space(),
        Some(space1),
        "the menu bar, and so the focused desktop, is on the first display"
    );

    let on_screen2 = CGPoint::new(screen2.origin.x + 10., screen2.origin.y + 10.);
    crate::sys::window_server::set_cursor_location_override(Some(on_screen2));
    reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::DestroySpace))
        .expect("destroying the pointed-at desktop succeeds");
    crate::sys::window_server::set_cursor_location_override(None);

    assert_eq!(
        sa::space_destroys(),
        vec![space2.get()],
        "the desktop under the pointer, not the one holding the focused window"
    );
}

/// The other half of the bargain: sometimes the desktop you mean is the one
/// you are working in, whatever the pointer happens to be sitting on. That is
/// what `space_target = "focus"` keeps, and it is the pre-pointer behaviour
/// exactly — the focused desktop, straight from the window server.
#[test]
fn space_target_focus_ignores_the_pointer() {
    use crate::model::reactor::Command;
    use crate::sys::scripting_addition::test_hooks as sa;

    let (mut reactor, _wid, _wsid, _space1, space2, _frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    sa::set_available(true);
    reactor.config.settings.space_target = crate::common::config::SpaceCommandTarget::Focus;

    let on_screen2 = CGPoint::new(screen2.origin.x + 10., screen2.origin.y + 10.);
    crate::sys::window_server::set_cursor_location_override(Some(on_screen2));
    reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::DestroySpace))
        .expect("destroying the focused desktop succeeds");
    crate::sys::window_server::set_cursor_location_override(None);

    assert_eq!(sa::space_destroys(), vec![
        crate::sys::space_switch::active_space().get()
    ]);
    assert_ne!(sa::space_destroys(), vec![space2.get()]);
}

/// Create had the same anchor and so the same bug: it appended to whichever
/// display held the menu bar. The reorder that follows is not exercised here —
/// the display's desktops are stated by an override that the addition, stubbed
/// under test, does not add to — but which display was asked is the whole
/// question.
#[test]
fn space_create_anchors_on_the_pointed_at_desktop() {
    use crate::model::reactor::Command;
    use crate::sys::screen::ManagedDisplaySpaces;
    use crate::sys::scripting_addition::test_hooks as sa;

    let (mut reactor, _wid, _wsid, space1, space2, _frame, screen2) =
        reactor_with_window_on_space1_two_displays();
    sa::set_available(true);
    crate::sys::screen::set_managed_display_spaces_override(Some(vec![
        ManagedDisplaySpaces {
            display_uuid: "display-1".to_string(),
            spaces: vec![space1],
        },
        ManagedDisplaySpaces {
            display_uuid: "display-2".to_string(),
            spaces: vec![space2],
        },
    ]));

    let on_screen2 = CGPoint::new(screen2.origin.x + 10., screen2.origin.y + 10.);
    crate::sys::window_server::set_cursor_location_override(Some(on_screen2));
    let _ = reactor.handle_ipc_command(Command::Reactor(ReactorCommand::CreateSpace));
    crate::sys::window_server::set_cursor_location_override(None);
    crate::sys::screen::set_managed_display_spaces_override(None);

    assert_eq!(sa::space_creations(), vec![space2.get()]);
}

/// The other silent path: a command whose target does not exist at all. It
/// used to return the same success as one that worked.
#[test]
fn moving_a_window_to_a_space_that_does_not_exist_reports_it() {
    use crate::model::reactor::Command;

    let mut reactor = test_reactor();
    let error = reactor
        .handle_ipc_command(Command::Reactor(ReactorCommand::MoveWindowToSpace {
            index: 9999,
            follow: false,
        }))
        .expect_err("there is no macOS space 9999");
    assert!(
        error.contains("9999"),
        "the message names the space asked for: {error:?}"
    );
}

/// `space move-window` files the window on the desktop it sent it to at
/// once (SP-10), rather than waiting for the window server to say so. The
/// merged reactor commits a native move only from an authoritative snapshot,
/// and in the meantime the window inventory its order-out asks for -- back
/// within a few milliseconds -- resolves the window to the desktop its
/// assignment still names, and asks for it to be sent back there. That
/// pending transfer then held the window on the desktop it had left: `query
/// windows` listed it there for as long as anyone looked, while it was on
/// screen on the other (focus-warps move-follow-same-display, 2026-11-22).
#[test]
fn a_window_sent_to_another_desktop_is_filed_there_at_once() {
    use crate::model::reactor::Command;
    use crate::sys::screen::ManagedDisplaySpaces;
    use crate::sys::scripting_addition::test_hooks as sa;

    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let (here, there) = (SpaceId::new(1), SpaceId::new(2));
    apps.make_app_and_settle_on_screen(&mut reactor, screen, here, 1, make_windows(2));
    let sent = WindowId::new(1, 1);
    let wsid = reactor.test_window_server_id(sent);
    // A desktop already laid out, as one the user has been to is.
    let _ = reactor.test_workspace_ids(there);
    reactor.handle_test_layout_event(LayoutEvent::SpaceExposed(there, screen.size));
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_event(Event::ApplicationMainWindowChanged(1, Some(sent), Quiet::No));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.main_window(), Some(sent));

    sa::set_available(true);
    crate::sys::screen::set_managed_display_spaces_override(Some(vec![ManagedDisplaySpaces {
        display_uuid: "test-display-0".to_string(),
        spaces: vec![here, there],
    }]));
    let reply = reactor.handle_ipc_command(Command::Reactor(ReactorCommand::MoveWindowToSpace {
        index: 2,
        follow: false,
    }));
    crate::sys::screen::set_managed_display_spaces_override(None);
    assert!(reply.is_ok(), "{reply:?}");
    assert!(sa::window_moves().contains(&(wsid.as_u32(), there.get())));
    // In the tree of the desktop it went to, dormant as that is: the snapshot
    // that shows it can come while refreshes are blocked -- the switch's own
    // echo invalidates the topology while the reactor is still taking in the
    // snapshot that reports it -- and then neither that snapshot's window
    // reconcile nor the identical one after it puts the window in, and
    // arriving there has nothing to focus (FO-04).
    assert_eq!(
        reactor.layout_manager.layout_engine.space_with_window(sent),
        Some(there),
        "the window is in the tree of the desktop it was sent to"
    );

    // The window server orders the window out and shows it on the other
    // desktop. The inventory the order-out asked for lands before any
    // snapshot reports the move, and still reads the window on the desktop
    // it left, as the guest's did.
    reactor.handle_event(Event::WindowServerHidden(wsid));
    reactor.handle_event(Event::WindowServerAppeared(wsid, there, SpaceEventKind::User));
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![here.get()]));
    apps.simulate_until_quiet(&mut reactor);
    // Then the snapshot: the desktop that stayed shows the window that
    // stayed, and the one sent is on the desktop nobody is looking at.
    crate::sys::window_server::set_window_spaces_override(wsid, Some(vec![there.get()]));
    let stayed = reactor.test_window_server_id(WindowId::new(1, 2));
    reactor.handle_event(space_state_event_with(
        vec![screen],
        vec![Some(here)],
        |snapshot| {
            snapshot.membership_complete = true;
            snapshot.display_space_ids.insert("test-display-0".into(), vec![here, there]);
            snapshot.active_window_spaces.insert(stayed, here);
        },
    ));
    apps.simulate_until_quiet(&mut reactor);
    crate::sys::window_server::set_window_spaces_override(wsid, None);
    sa::set_available(false);

    assert_eq!(
        reactor.assigned_space_for_window_id(sent),
        Some(there),
        "the window is filed on the desktop it was sent to"
    );
    let transfer = reactor.state.windows.record(sent).and_then(|record| record.pending_transfer());
    assert!(
        transfer.is_none_or(|transfer| transfer.requested_space == there),
        "nothing is holding it for the desktop it left: {transfer:?}"
    );
    assert!(
        !reactor.query_windows(Some(here)).iter().any(|window| window.id == sent),
        "the desktop it left no longer lists it"
    );
}

/// Which window is key is kept through a topology quarantine; only acting on
/// it waits for the topology. A switch rift makes is echoed by Dock's
/// notification, whose invalidation quarantines window-server events for the
/// next ~100 ms, and the focus change that lands the window just sent was
/// dropped there with them: the main window stayed the one macOS had made
/// key for a moment on the other display, so `query windows` named it
/// focused and the next `space move-window` moved it (focus-warps
/// move-follow-same-display, FO-16 "agrees" across the spaces group).
#[test]
fn a_focus_change_during_a_quarantine_still_names_the_main_window() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::ZERO, CGSize::new(1000., 800.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let (left, sent) = (WindowId::new(1, 1), WindowId::new(1, 2));
    reactor.handle_event(Event::ApplicationGloballyActivated(1));
    reactor.handle_loop_event(Event::WindowServerFocusChanged(left, space));
    apps.simulate_until_quiet(&mut reactor);
    assert_eq!(reactor.main_window(), Some(left));

    reactor.handle_loop_event(Event::TopologyInvalidated(next_test_topology_revision()));
    assert!(reactor.refreshes_blocked(), "the quarantine is on");
    reactor.handle_loop_event(Event::WindowServerFocusChanged(sent, space));

    assert_eq!(
        reactor.main_window(),
        Some(sent),
        "the window the window server has key is the main window"
    );
}

/// The float toggle is the one command whose effect can leave no trace: a
/// window already sitting on the frame the layout hands it does not move, and
/// one that lands in a stack covers its neighbours exactly. The halo is the
/// only thing that reports it, so the outcome has to carry the transition —
/// and the direction, which the engine does not report either.
#[test]
fn the_float_toggle_reports_which_way_it_went() {
    let (mut reactor, wid, _space, _screen, _floating_frame) = reactor_with_floating_window();

    let tiled = halo_requested_by(&mut reactor, LayoutCommand::ToggleWindowFloating);
    assert_eq!(tiled, Some((wid, true)));
    assert!(!reactor.layout_manager.layout_engine.is_window_floating(wid));

    let floated = halo_requested_by(&mut reactor, LayoutCommand::ToggleWindowFloating);
    assert_eq!(floated, Some((wid, false)));
    assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
}

/// The halo a layout command asks for, read off its `Changes` before they
/// are committed.
fn halo_requested_by(reactor: &mut Reactor, command: LayoutCommand) -> Option<(WindowId, bool)> {
    let mut halo = None;
    reactor.commit_test(|reactor, changes| {
        reactor.dispatch_layout_command(changes, command, reactor.command_context_space(), false);
        halo = changes.post_arrange_halo;
    });
    halo
}

/// Commands that are not the float toggle leave it alone, so an ordinary move
/// does not flash anything.
#[test]
fn other_layout_commands_do_not_ask_for_a_halo() {
    let (mut reactor, _wid, _space, _screen, _floating_frame) = reactor_with_floating_window();
    let moved = halo_requested_by(&mut reactor, LayoutCommand::MoveNode(Direction::Left));
    assert_eq!(moved, None);
}

/// The flash has to survive a toggle that moves nothing, which is the whole
/// reason it exists. Arrange writes no frames and reports no change when the
/// window is already where the layout wants it, so anything gated on that
/// would go quiet in exactly the case the user cannot read for themselves.
#[test]
fn a_toggle_that_moves_nothing_still_flashes() {
    let (mut reactor, wid, space, _screen, _floating_frame) = reactor_with_floating_window();
    reactor.config.settings.ui.tile_halo.enabled = true;

    let (tx, mut rx) = crate::actor::channel();
    reactor.communication_manager.tile_halo_tx = Some(tx);

    // Put the floating window on the frame the layout would give it anyway:
    // the only window in the workspace takes the whole screen less the gaps.
    // Tiled once to read that frame, and floated again, there.
    let _ = halo_requested_by(&mut reactor, LayoutCommand::ToggleWindowFloating);
    let tiled_frame = reactor.state.windows.window(wid).map(|window| window.frame_monotonic);
    let _ = halo_requested_by(&mut reactor, LayoutCommand::ToggleWindowFloating);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
    while rx.try_recv().is_ok() {}
    if let Some(frame) = tiled_frame
        && let Some(window) = reactor.state.windows.window_mut(wid)
    {
        window.frame_monotonic = frame;
    }
    let workspace = reactor.state.windows.workspace_for_window(wid).expect("workspace");
    reactor.layout_manager.layout_engine.store_floating_position(
        workspace,
        wid,
        tiled_frame.expect("frame"),
    );
    let _ = space;

    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);

    let (_span, event) = rx.try_recv().expect("the toggle has to flash the halo");
    assert!(
        matches!(event, crate::actor::tile_halo::Event::Flash {
            kind: crate::ui::tile_halo::HaloKind::Tiled { .. },
            ..
        }),
        "a window joining the tree flashes in the tile direction: {event:?}"
    );
}

/// An alt-drag resize of a tile has to move the boundary with the pointer and
/// leave no gap behind it (DR-17, DR-18).
///
/// Every write rift makes is followed, a few milliseconds later, by the app's
/// own move/resize notification carrying the frame the window had *before* it
/// — unrequested, with the button still down. Read as the user resizing the
/// window, each one rolled the split ratio back a step: the dragged window was
/// written to the pointer again on the next update while its neighbour stayed
/// behind, so the boundary between them opened a gap, and a drag short enough
/// to end on a rollback did nothing at all.
#[test]
fn a_modifier_resize_carries_the_neighbour_with_it() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(2560., 1400.));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    apps.make_app_and_settle(&mut reactor, 1, make_windows(2));

    let left = WindowId::new(1, 1);
    let right = WindowId::new(1, 2);
    let start = apps.windows[&right].frame;
    let wsid = reactor.test_window_server_id(right);

    // Pressed just inside the right tile's left edge, as the user does.
    let at = CGPoint::new(start.origin.x + 60., start.mid().y);
    reactor.handle_event(Event::ModifierMouseDown {
        button: crate::actor::drag::MouseButton::Right,
        point: at,
        action: crate::common::config::MouseDragAction::Resize,
        window: Some(wsid),
    });

    // The tap hands on the pointer, measured from the press by the drag.
    for dx in [-1.3, 58.7, 153.0, 200.0] {
        let before = apps.windows[&right].frame;
        reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
            point: CGPoint::new(at.x + dx, at.y),
        }));
        apps.simulate_until_quiet(&mut reactor);
        let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
        reactor.handle_event(Event::WindowFrameChanged(
            right,
            before,
            Some(txid),
            Requested(false),
            Some(crate::sys::event::MouseState::Down),
        ));
        apps.simulate_until_quiet(&mut reactor);

        let dragged = apps.windows[&right].frame;
        let neighbour = apps.windows[&left].frame;
        assert!(
            (dragged.origin.x - (start.origin.x + dx)).abs() < 2.,
            "the dragged edge follows the pointer: {dragged:?} at dx={dx}"
        );
        assert!(
            (neighbour.max().x - dragged.origin.x).abs() < 2.,
            "no gap opens behind it: {neighbour:?} then {dragged:?}"
        );
    }

    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Right));
    apps.simulate_until_quiet(&mut reactor);

    // The last notification the app queued lands after the release.
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    reactor.handle_event(Event::WindowFrameChanged(
        right,
        start,
        Some(txid),
        Requested(false),
        Some(crate::sys::event::MouseState::Up),
    ));
    apps.simulate_until_quiet(&mut reactor);

    let dragged = apps.windows[&right].frame;
    let neighbour = apps.windows[&left].frame;
    assert!(
        (dragged.origin.x - (start.origin.x + 200.)).abs() < 2.,
        "the resize survives the release: {dragged:?}"
    );
    assert!(
        (neighbour.max().x - dragged.origin.x).abs() < 2.,
        "and so does the neighbour: {neighbour:?} then {dragged:?}"
    );
}

/// And it has to survive an app that applies none of it until after the
/// release.
///
/// Electron apps — ChatGPT and Zen, where Eric hit this — are slow enough that
/// rift's writes supersede one another before the app touches a single one, so
/// the frame it eventually reports is the one it had when the drag began. Its
/// notifications are also generated before the release and delivered after it,
/// and against the frame rift last asked for such a report reads as a window
/// refusing to shrink. Remembered as a minimum, that size is exactly the one
/// the user was dragging away from: the arrange it asks for pins the tile back
/// at it and the whole resize vanishes a few milliseconds after the button
/// comes up.
#[test]
fn a_slow_apps_report_delivered_after_the_release_is_not_a_refusal() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(2560., 1400.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    // The trace this came from was a bsp desktop, and only bsp holds a window
    // to a learnt minimum; traditional tiling ignores one for a window the
    // accessibility API calls resizable.
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Bsp,
    });
    apps.simulate_until_quiet(&mut reactor);

    let right = WindowId::new(1, 2);
    let start = apps.windows[&right].frame;
    let wsid = reactor.test_window_server_id(right);

    let at = CGPoint::new(start.origin.x + 60., start.mid().y);
    reactor.handle_event(Event::ModifierMouseDown {
        button: crate::actor::drag::MouseButton::Right,
        point: at,
        action: crate::common::config::MouseDragAction::Resize,
        window: Some(wsid),
    });
    // The app applies nothing and answers nothing while the drag runs:
    // dropping every request on the floor is what an app whose writes are
    // superseding each other looks like from here.
    for dx in [20., 120., 200.] {
        reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
            point: CGPoint::new(at.x + dx, at.y),
        }));
        let _ = apps.requests();
    }
    reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Right));
    let _ = apps.requests();

    // Only now does it answer rift's last write — carrying the frame it still
    // has, which is the one it had before the drag.
    let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
    reactor.handle_event(Event::WindowFrameChanged(
        right,
        start,
        Some(txid),
        Requested(false),
        Some(crate::sys::event::MouseState::Up),
    ));

    let laid_out = test_layout(&mut reactor, space, screen)
        .into_iter()
        .find(|(wid, _)| *wid == right)
        .map(|(_, frame)| frame)
        .expect("the dragged tile is still in the layout");
    assert!(
        (laid_out.origin.x - (start.origin.x + 200.)).abs() < 2.,
        "the resize has to outlive the app's stale report: {laid_out:?} \
         against a drag from {start:?}"
    );
}

/// A stack lives in the shape of the tree, and the only way back into a tree
/// is `add_window_after_selection` — beside whatever happens to be selected.
/// So a window that leaves its tree and returns does not come back to its own
/// place unless something remembers where that was, and across a display
/// change several windows leave, one after another.
///
/// Each removal used to snapshot the tree it could see at that moment, which
/// by the second window is a tree the first has already been cut out of. Every
/// one of those snapshots is restored as its window comes home, so the last to
/// arrive overwrote the rest with the most threadbare reading of all. The
/// stack came back with its members in whatever order they returned.
///
/// This is the shape the VM churn harness reported for `stack-across-churn`:
/// the same windows, the same stack, a different order — and, when the stacked
/// container was left empty long enough to be pruned, no stack at all.
#[test]
fn a_stack_keeps_its_order_through_the_desktops_a_display_attach_walks_it_over() {
    use crate::sys::window_server::{
        set_space_window_list_for_space_override, set_window_spaces_override,
    };

    /// Every stacked container, as its ordered members — what the harness
    /// compares across a churn.
    fn stacks(reactor: &mut Reactor, space: SpaceId) -> Vec<(Vec<u32>, rift_protocol::LayoutKind)> {
        fn walk(
            node: &rift_protocol::ContainerTreeNode,
            out: &mut Vec<(Vec<u32>, rift_protocol::LayoutKind)>,
        ) {
            if let Some(
                kind @ (rift_protocol::LayoutKind::HorizontalStack
                | rift_protocol::LayoutKind::VerticalStack),
            ) = node.layout_kind
            {
                let members: Vec<u32> = node
                    .children
                    .iter()
                    .filter_map(|child| child.window_id)
                    .map(|w| w.idx)
                    .collect();
                if !members.is_empty() {
                    out.push((members, kind));
                }
            }
            for child in &node.children {
                walk(child, out);
            }
        }
        let mut out = Vec::new();
        walk(
            &reactor
                .query_layout_state(Some(space.get()), None)
                .expect("the survivor's desktop has a layout")
                .container_tree,
            &mut out,
        );
        out
    }

    let survivor = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
    let arriving = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(2560., 1440.));
    let (space1, space2) = (SpaceId::new(1), SpaceId::new(2));
    let (mut apps, mut reactor) = test_context();

    apps.make_app_and_settle_on_screen(&mut reactor, survivor, space1, 1, make_windows(4));
    // Real windows carry a bundle id, which is what lets the return recognise
    // a window after another tree has resized it.
    for idx in 1..=4 {
        reactor.state.windows.window_mut(WindowId::new(1, idx)).unwrap().info.bundle_id =
            Some("com.test.app".to_string());
    }
    // bsp has no stacked containers and scrolling moves the window to the next
    // column instead, so only traditional can hold one; and `toggle-stack`
    // acts on the selected *container*, which is why the selection is walked
    // up to the parent split first. Without the ascend this tests nothing.
    reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
        workspace: None,
        mode: LayoutMode::Traditional,
    });
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_test_layout_command(LayoutCommand::Ascend);
    reactor.handle_test_layout_command(LayoutCommand::ToggleStack);
    apps.simulate_until_quiet(&mut reactor);

    let before = stacks(&mut reactor, space1);
    assert_eq!(
        before.len(),
        1,
        "the setup must build exactly one stack: {before:?}"
    );
    assert_eq!(before[0].0.len(), 4, "with every window in it: {before:?}");

    let wsids: Vec<_> = (1..=4)
        .map(|idx| reactor.test_window_server_id(WindowId::new(1, idx)))
        .collect();
    let attach = |reactor: &mut Reactor, shown: SpaceId| {
        let windows: Vec<_> = wsids.iter().map(|wsid| (*wsid, shown)).collect();
        reactor.handle_event(space_state_event_with(
            vec![survivor, arriving],
            vec![Some(space1), Some(space2)],
            move |state| {
                state.display_set_changed = true;
                state.should_force_refresh_layout = true;
                state.membership_complete = true;
                state.display_space_ids.insert("test-display-0".to_string(), vec![space1]);
                state.display_space_ids.insert("test-display-1".to_string(), vec![space2]);
                for (wsid, space) in windows {
                    state.active_window_spaces.insert(wsid, space);
                }
            },
        ));
    };

    // The display arrives, and for a report the window server names the
    // survivor's windows on the desktop it has just minted for it.
    for wsid in &wsids {
        set_window_spaces_override(*wsid, Some(vec![space2.get()]));
    }
    set_space_window_list_for_space_override(space1.get(), Some(vec![]));
    set_space_window_list_for_space_override(
        space2.get(),
        Some(wsids.iter().map(|wsid| wsid.as_u32()).collect()),
    );
    attach(&mut reactor, space2);
    apps.simulate_until_quiet(&mut reactor);
    assert!(
        stacks(&mut reactor, space1).is_empty(),
        "the windows really have to leave the survivor's tree, or the return proves nothing"
    );

    // It corrects itself: they never moved.
    for wsid in &wsids {
        set_window_spaces_override(*wsid, Some(vec![space1.get()]));
    }
    set_space_window_list_for_space_override(
        space1.get(),
        Some(wsids.iter().map(|wsid| wsid.as_u32()).collect()),
    );
    set_space_window_list_for_space_override(space2.get(), Some(vec![]));
    attach(&mut reactor, space1);
    apps.simulate_until_quiet(&mut reactor);

    let after = stacks(&mut reactor, space1);
    for wsid in &wsids {
        set_window_spaces_override(*wsid, None);
    }
    set_space_window_list_for_space_override(space1.get(), None);
    set_space_window_list_for_space_override(space2.get(), None);

    assert_eq!(after, before, "the attach must give the stack back as it was");
}

/// Unminimizing a floating window tiled it: minimizing dropped the floating
/// mark, and nothing on the way back asked the app rules again.
#[test]
fn a_minimized_float_comes_back_floating() {
    let (mut apps, mut reactor) = test_context();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(2));
    let float = WindowId::new(1, 2);
    reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, float));
    reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
    apps.simulate_until_quiet(&mut reactor);
    assert!(reactor.layout_manager.layout_engine.is_window_floating(float));
    assert_eq!(test_layout(&mut reactor, space, screen).len(), 1);

    reactor.handle_event(Event::WindowMinimized(float));
    apps.simulate_until_quiet(&mut reactor);
    reactor.handle_event(Event::WindowDeminiaturized(float));
    apps.simulate_until_quiet(&mut reactor);

    assert!(reactor.layout_manager.layout_engine.is_window_floating(float));
    let tiled: Vec<_> = reactor
        .layout_manager
        .layout_engine
        .windows_on_space_in_layout_order(space)
        .into_iter()
        .filter(|w| !reactor.layout_manager.layout_engine.is_window_floating(*w))
        .collect();
    assert_eq!(tiled, vec![WindowId::new(1, 1)]);
}

#[test]
fn focus_display_measures_from_a_fullscreen_display_with_the_menu_bar() {
    let (mut apps, mut reactor) = test_context();
    let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
    reactor.communication_manager.raise_manager_tx = raise_manager_tx;

    // The laptop on the left is showing a native-fullscreen app, so it has no
    // managed desktop and the command space falls through to the right-hand
    // display. Keyboard focus, and the menu bar, are still on the laptop.
    let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
    let right_space = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![left, right], vec![
        None,
        Some(right_space),
    ]));
    let mut windows = make_windows(1);
    windows[0].frame.origin = CGPoint::new(1100., 100.);
    reactor.handle_events(apps.make_app_with_opts(1, windows, None, false, true));
    apps.simulate_until_quiet(&mut reactor);
    while raise_manager_rx.try_recv().is_ok() {}

    crate::sys::screen::set_active_menu_bar_display_override(Some("test-display-0"));
    reactor.handle_event(Event::Command(Command::Reactor(ReactorCommand::FocusDisplay(
        DisplaySelector::Direction(Direction::Right),
    ))));
    crate::sys::screen::set_active_menu_bar_display_override(None);

    let msg = raise_manager_rx
        .try_recv()
        .expect("focusing right from the fullscreen display should raise a window")
        .1;
    let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
        panic!("Unexpected event: {msg:?}");
    };
    assert_eq!(focus_window.map(|(wid, _)| wid), Some(WindowId::new(1, 1)));
}

mod unmanaged_focus {
    use test_log::test;

    use super::*;

    fn reactor_with_tiled_window() -> (Reactor, CGRect, SpaceId, WindowId) {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let main = WindowId::new(1, 1);
        reactor.add_test_window(
            main,
            WindowServerId::new(101),
            Some(space),
            CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.)),
        );
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, main, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, main));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::WindowServerFocusChanged(main, space));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));
        (reactor, screen, space, main)
    }

    /// Premiere in front: its main window is tracked but not admitted. The
    /// toggle must not reach back to the last managed window.
    #[test]
    fn toggle_floating_with_an_unmanaged_window_in_front_does_nothing() {
        let (mut reactor, screen, space, main) = reactor_with_tiled_window();
        reactor.add_test_app(2);
        let unmanaged = WindowId::new(2, 1);
        reactor.add_test_window_with_manageability(
            unmanaged,
            WindowServerId::new(201),
            Some(space),
            CGRect::new(CGPoint::new(200., 150.), CGSize::new(1000., 600.)),
            false,
        );
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(unmanaged, space));

        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));

        assert!(!reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(unmanaged));
        assert!(!has_window_in_layout(&mut reactor, space, screen, unmanaged));
    }

    /// An app in front whose window rift never resolved at all (no AX main
    /// window, nothing under the window server focus) is treated the same.
    #[test]
    fn toggle_floating_with_a_windowless_foreign_app_in_front_does_nothing() {
        let (mut reactor, screen, space, main) = reactor_with_tiled_window();
        reactor.add_test_app(2);
        reactor.handle_event(Event::WindowDestroyed(main));
        // `main` is still in the layout for this test's purpose: re-add it so
        // only the focus bookkeeping is reset, not the window itself.
        reactor.add_test_window(
            main,
            WindowServerId::new(101),
            Some(space),
            CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.)),
        );
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, main, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, main));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, main));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        assert_eq!(reactor.main_window(), None);

        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));

        assert!(!reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
    }

    /// Premiere from the Dock: the tracker learns its window through AX
    /// (`AXFocusedWindow`) but the engine never gets a `WindowFocused` for it,
    /// so its focus record still points at the last managed window. The
    /// toggle must act on Premiere and leave that window alone.
    #[test]
    fn toggle_floating_acts_on_the_admitted_window_in_front_not_the_engines_stale_focus() {
        let (mut reactor, screen, space, main) = reactor_with_tiled_window();
        reactor.add_test_app(2);
        reactor.main_window_tracker.register_app_for_test(2);
        let premiere = WindowId::new(2, 1);
        reactor.add_test_window(
            premiere,
            WindowServerId::new(201),
            Some(space),
            CGRect::new(CGPoint::new(200., 150.), CGSize::new(1000., 600.)),
        );
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, premiere, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, premiere));
        // Floating, like everything under a float-by-default catch-all.
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, premiere));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::ToggleWindowFloating,
        );
        assert!(reactor.layout_manager.layout_engine.is_window_floating(premiere));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, main));
        // Engine focus is still on `main` from the helper.
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));

        // Dock activation: global activation plus the AX main-window
        // resolution, no window-server focus event.
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationMainWindowChanged(2, Some(premiere), Quiet::No));
        assert_eq!(reactor.main_window(), Some(premiere));
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(main),
            "precondition: the engine's focus record is stale"
        );

        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));

        assert!(!reactor.layout_manager.layout_engine.is_window_floating(premiere));
        assert!(has_window_in_layout(&mut reactor, space, screen, premiere));
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
    }

    /// The managed window in front still toggles.
    #[test]
    fn toggle_floating_with_the_managed_window_in_front_still_works() {
        let (mut reactor, screen, space, main) = reactor_with_tiled_window();
        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));
        assert!(reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(!has_window_in_layout(&mut reactor, space, screen, main));
    }

    /// A command on the window of an app rift never took on asks the
    /// controller to take it on, so the next press finds it managed.
    #[test]
    fn a_command_on_an_app_with_no_actor_asks_for_it_to_be_adopted() {
        let (mut reactor, _screen, _space, _main) = reactor_with_tiled_window();
        let (tx, mut wm_rx) = crate::actor::channel();
        reactor.communication_manager.wm_sender = Some(tx);
        reactor.handle_event(Event::ApplicationGloballyActivated(9));

        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));

        let mut adopted = Vec::new();
        while let Ok((_span, event)) = wm_rx.try_recv() {
            if let WmEvent::AdoptApp(pid) = event {
                adopted.push(pid);
            }
        }
        assert_eq!(adopted, vec![9]);
    }

    /// An app rift does have an actor for is not adopted again just because
    /// its window in front is one rift leaves alone.
    #[test]
    fn a_command_on_a_known_app_does_not_ask_for_adoption() {
        let (mut reactor, _screen, _space, _main) = reactor_with_tiled_window();
        reactor.add_test_app(2);
        let (tx, mut wm_rx) = crate::actor::channel();
        reactor.communication_manager.wm_sender = Some(tx);
        reactor.handle_event(Event::ApplicationGloballyActivated(2));

        reactor.handle_event(Event::Command(Command::Layout(
            LayoutCommand::ToggleWindowFloating,
        )));

        while let Ok((_span, event)) = wm_rx.try_recv() {
            assert!(!matches!(event, WmEvent::AdoptApp(_)), "unexpected {event:?}");
        }
    }
}

mod removal_scrubs_every_tree {
    use test_log::test;

    use super::*;

    /// A drop on another display reassigns the window before the removal
    /// runs. The removal must still take it out of the tree it is actually
    /// in, or it ends up tiled on both displays and bounces between them.
    #[test]
    fn a_window_reassigned_before_removal_leaves_its_old_tree() {
        let (mut reactor, wid, _wsid, space1, space2, _frame, screen2) =
            reactor_with_window_on_space1_two_displays();
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space1, wid));
        let screen1 = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        assert!(has_window_in_layout(&mut reactor, space1, screen1, wid));

        // The store now says space2, as after a drop there; the tree has not
        // been told yet.
        let target = reactor
            .layout_manager
            .layout_engine
            .workspaces()
            .active_workspace(space2)
            .unwrap();
        assert!(
            reactor
                .layout_manager
                .layout_engine
                .workspaces_mut()
                .assign_window_to_workspace(&mut reactor.state.windows, space2, wid, target)
        );
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wid));
        assert!(!has_window_in_layout(&mut reactor, space1, screen1, wid));

        // The removal let the record go too; the window arrives on the other
        // display as any window does, assigned first.
        assert!(
            reactor
                .layout_manager
                .layout_engine
                .workspaces_mut()
                .assign_window_to_workspace(&mut reactor.state.windows, space2, wid, target)
        );
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space2, wid));
        assert!(has_window_in_layout(&mut reactor, space2, screen2, wid));
        assert!(!has_window_in_layout(&mut reactor, space1, screen1, wid));
    }
}

/// AppKit window tabbing: every tab is a window of its own at one frame, and
/// switching tabs orders one out and the other in. See `native_tabs`.
mod native_tabs {
    use test_log::test;

    use super::*;
    use crate::sys::window_server::{
        set_window_ordered_in_override, set_window_spaces_override, set_window_suitability_override,
    };

    // High pids keep the synthetic window-server ids (pid * 10_000 + n) clear
    // of real windows, which unbacked queries still reach under test.
    const TABS: pid_t = 91;
    const OTHER: pid_t = 92;

    struct Tabs {
        apps: Apps,
        reactor: Reactor,
        screen: CGRect,
        space: SpaceId,
        overridden: Vec<WindowServerId>,
    }

    impl Drop for Tabs {
        fn drop(&mut self) {
            crate::sys::window_server::set_visible_spaces_override(None);
            for wsid in self.overridden.drain(..) {
                set_window_ordered_in_override(wsid, None);
                set_window_spaces_override(wsid, None);
                set_window_suitability_override(wsid, None);
            }
        }
    }

    impl Tabs {
        /// A tabbed app's shown tab and another app's window, both tiled.
        /// `float_by_default` adds a catch-all float rule for the tabbed app,
        /// with its tab tiled by hand, as a `manage off` config has it.
        fn new(float_by_default: bool) -> Tabs { Tabs::with_layout(float_by_default, None) }

        fn with_layout(float_by_default: bool, mode: Option<LayoutMode>) -> Tabs {
            let settings = crate::common::config::VirtualWorkspaceSettings {
                app_rules: if float_by_default {
                    vec![crate::common::config::AppWorkspaceRule {
                        app_id: Some(format!("com.testapp{TABS}")),
                        floating: true,
                        ..Default::default()
                    }]
                } else {
                    vec![]
                },
                ..Default::default()
            };
            let mut reactor = test_reactor_with_workspace_settings(&settings);
            reactor.config.virtual_workspaces = settings;
            let mut tabs = Tabs {
                apps: Apps::new(),
                reactor,
                screen: CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.)),
                space: SpaceId::new(1),
                overridden: vec![],
            };
            let (screen, space) = (tabs.screen, tabs.space);
            // The window server shows the desktop, which is what lets the
            // ghost rule set aside a tab it has ordered out (WL-10).
            crate::sys::window_server::set_visible_spaces_override(Some(vec![space.get()]));
            tabs.reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
            if let Some(mode) = mode {
                tabs.reactor.handle_test_layout_command(LayoutCommand::SetWorkspaceLayout {
                    workspace: None,
                    mode,
                });
            }
            tabs.apps.make_app_and_settle(&mut tabs.reactor, TABS, make_windows(1));
            tabs.apps.make_app_and_settle(&mut tabs.reactor, OTHER, make_windows(1));
            let first = WindowId::new(TABS, 1);
            if float_by_default {
                assert!(tabs.reactor.layout_manager.layout_engine.is_window_floating(first));
                tabs.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, first));
                tabs.reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
                tabs.apps.simulate_until_quiet(&mut tabs.reactor);
            }
            let wsid = tabs.reactor.test_window_server_id(first);
            tabs.drawn(wsid, true);
            assert_eq!(tabs.layout().len(), 2, "both windows start tiled");
            tabs
        }

        fn drawn(&mut self, wsid: WindowServerId, drawn: bool) {
            set_window_ordered_in_override(wsid, Some(drawn));
            set_window_spaces_override(
                wsid,
                Some(if drawn {
                    vec![self.space.get()]
                } else {
                    vec![]
                }),
            );
            set_window_suitability_override(wsid, Some(true));
            self.overridden.push(wsid);
        }

        fn layout(&mut self) -> Vec<(WindowId, CGRect)> {
            test_layout(&mut self.reactor, self.space, self.screen)
        }

        fn frame(&self, wid: WindowId) -> CGRect {
            self.reactor.state.windows.window(wid).unwrap().frame_monotonic
        }

        /// What the window server reports when `from`'s tab is swapped for
        /// `to`'s, in the order it reports it. `to` is discovered afterwards
        /// if rift has not seen it before.
        fn switch(&mut self, from: WindowId, to: WindowId, to_wsid: WindowServerId) {
            let from_wsid = self.reactor.test_window_server_id(from);
            let frame = self.frame(from);
            let known = self.reactor.state.windows.window(to).is_some();
            self.drawn(from_wsid, false);
            self.drawn(to_wsid, true);
            self.reactor.track_test_window_server_info(to_wsid, TABS, frame);
            let space = self.space;
            self.reactor.handle_events(vec![
                Event::WindowServerHidden(from_wsid),
                Event::WindowServerUnhidden(to_wsid),
                Event::WindowServerAppeared(to_wsid, space, SpaceEventKind::User),
                Event::WindowServerDestroyed(from_wsid, space, SpaceEventKind::User),
            ]);
            self.apps.simulate_until_quiet(&mut self.reactor);
            if !known {
                let mut info = make_window(to.idx.get() as usize);
                info.frame = frame;
                info.sys_id = Some(to_wsid);
                self.apps.windows.insert(to, TestWindowState { frame, ..Default::default() });
                self.reactor.discover_test_windows(TABS, vec![(to, info)], vec![to]);
                self.apps.simulate_until_quiet(&mut self.reactor);
            }
        }
    }

    fn assert_holds_the_tile(tabs: &mut Tabs, shown: WindowId, hidden: WindowId, tile: CGRect) {
        let layout = tabs.layout();
        assert_eq!(
            layout.len(),
            2,
            "exactly the shown tab and the other app's window are tiled: {layout:?}"
        );
        let frame = layout.iter().find(|(w, _)| *w == shown).map(|(_, f)| *f);
        assert_eq!(
            frame,
            Some(tile),
            "the shown tab holds the tile the other tab had"
        );
        assert!(
            layout.iter().all(|(w, _)| *w != hidden),
            "a hidden tab must not keep a tile: {layout:?}"
        );
    }

    /// The reported bug: under a catch-all float rule, the tab brought forward
    /// was a stranger to the rules and floated, and the tile collapsed.
    #[test]
    fn a_tab_seen_for_the_first_time_takes_the_tile() {
        let mut tabs = Tabs::new(true);
        let first = WindowId::new(TABS, 1);
        let second = WindowId::new(TABS, 2);
        let tile = tabs.layout().into_iter().find(|(w, _)| *w == first).unwrap().1;

        tabs.switch(first, second, WindowServerId::new(TABS as u32 * 10_000 + 2));

        assert_holds_the_tile(&mut tabs, second, first, tile);
        assert!(!tabs.reactor.layout_manager.layout_engine.is_window_floating(second));
    }

    /// Switching back and forth used to replay fullscreen slots whose
    /// snapshots held the hidden tab, leaving ghosts tiled beside the tab on
    /// screen.
    #[test]
    fn switching_tabs_back_and_forth_leaves_no_ghosts() {
        let mut tabs = Tabs::new(true);
        let first = WindowId::new(TABS, 1);
        let second = WindowId::new(TABS, 2);
        let third = WindowId::new(TABS, 3);
        let first_wsid = tabs.reactor.test_window_server_id(first);
        let second_wsid = WindowServerId::new(TABS as u32 * 10_000 + 2);
        let third_wsid = WindowServerId::new(TABS as u32 * 10_000 + 3);
        let tile = tabs.layout().into_iter().find(|(w, _)| *w == first).unwrap().1;

        tabs.switch(first, second, second_wsid);
        assert_holds_the_tile(&mut tabs, second, first, tile);
        tabs.switch(second, first, first_wsid);
        assert_holds_the_tile(&mut tabs, first, second, tile);
        tabs.switch(first, third, third_wsid);
        assert_holds_the_tile(&mut tabs, third, first, tile);
        tabs.switch(third, second, second_wsid);
        assert_holds_the_tile(&mut tabs, second, third, tile);
        tabs.switch(second, first, first_wsid);
        assert_holds_the_tile(&mut tabs, first, second, tile);
        assert!(
            tabs.layout().iter().all(|(w, _)| *w != third),
            "no tab left behind anywhere in the tree"
        );
    }

    /// Without any rule the new tab tiled, but was appended beside the
    /// selection instead of taking the tile of the tab it replaced.
    #[test]
    fn a_new_tab_takes_the_tile_under_default_rules() {
        let mut tabs = Tabs::new(false);
        let first = WindowId::new(TABS, 1);
        let second = WindowId::new(TABS, 2);
        let tile = tabs.layout().into_iter().find(|(w, _)| *w == first).unwrap().1;

        tabs.switch(first, second, WindowServerId::new(TABS as u32 * 10_000 + 2));

        assert_holds_the_tile(&mut tabs, second, first, tile);
    }

    /// A floating group stays floating: the tab brought forward is floated
    /// like the one it replaces, whatever the rules would do with it.
    #[test]
    fn a_floating_tab_hands_over_its_float() {
        let mut tabs = Tabs::new(false);
        let first = WindowId::new(TABS, 1);
        let second = WindowId::new(TABS, 2);
        let space = tabs.space;
        tabs.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, first));
        tabs.reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        tabs.apps.simulate_until_quiet(&mut tabs.reactor);
        assert!(tabs.reactor.layout_manager.layout_engine.is_window_floating(first));

        tabs.switch(first, second, WindowServerId::new(TABS as u32 * 10_000 + 2));

        let layout = tabs.layout();
        assert!(tabs.reactor.layout_manager.layout_engine.is_window_floating(second));
        assert!(
            layout.iter().all(|(w, _)| *w != second && *w != first),
            "{layout:?}"
        );
        assert_eq!(layout.len(), 1);
    }

    /// Closing the tab on screen shows the next one: it takes the tile. The
    /// tab closed is gone, so nothing holds its place in the tree; its old
    /// neighbour is the way back, which only tree layouts can record.
    #[test]
    fn closing_a_tab_hands_its_tile_to_the_next() {
        let mut tabs = Tabs::with_layout(true, Some(LayoutMode::Bsp));
        let first = WindowId::new(TABS, 1);
        let other = WindowId::new(OTHER, 1);
        let space = tabs.space;
        // Put the tab on the left, where appending would not land it.
        if tabs.layout()[0].0 != first {
            tabs.reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, first));
            tabs.reactor
                .handle_test_layout_command(LayoutCommand::MoveNode(Direction::Left));
            tabs.apps.simulate_until_quiet(&mut tabs.reactor);
        }
        assert_eq!(tabs.layout()[0].0, first);
        let tile = tabs.layout()[0].1;
        let first_wsid = tabs.reactor.test_window_server_id(first);
        let frame = tabs.frame(first);
        let second = WindowId::new(TABS, 2);
        let second_wsid = WindowServerId::new(TABS as u32 * 10_000 + 2);

        tabs.drawn(first_wsid, false);
        crate::sys::window_server::set_window_gone_override(first_wsid, true);
        tabs.drawn(second_wsid, true);
        tabs.reactor.track_test_window_server_info(second_wsid, TABS, frame);
        tabs.reactor.handle_events(vec![
            Event::WindowServerHidden(first_wsid),
            Event::WindowServerAppeared(second_wsid, space, SpaceEventKind::User),
            Event::WindowServerDestroyed(first_wsid, space, SpaceEventKind::User),
        ]);
        tabs.apps.simulate_until_quiet(&mut tabs.reactor);
        let mut info = make_window(2);
        info.frame = frame;
        info.sys_id = Some(second_wsid);
        tabs.apps
            .windows
            .insert(second, TestWindowState { frame, ..Default::default() });
        tabs.reactor.discover_test_windows(TABS, vec![(second, info)], vec![second]);
        tabs.apps.simulate_until_quiet(&mut tabs.reactor);
        crate::sys::window_server::set_window_gone_override(first_wsid, false);

        let layout = tabs.layout();
        assert_eq!(layout.len(), 2, "{layout:?}");
        assert_eq!(
            layout[0],
            (second, tile),
            "the next tab takes the closed tab's tile"
        );
        assert_eq!(layout[1].0, other);
    }

    /// A window that appears where a tab left but turns out not to be one
    /// rift manages must not leave the tab it was held for in the tree.
    #[test]
    fn a_hold_nobody_takes_over_is_let_go() {
        let mut tabs = Tabs::new(false);
        let first = WindowId::new(TABS, 1);
        let first_wsid = tabs.reactor.test_window_server_id(first);
        let frame = tabs.frame(first);
        let space = tabs.space;
        let stray = WindowId::new(TABS, 2);
        let stray_wsid = WindowServerId::new(TABS as u32 * 10_000 + 2);

        tabs.drawn(first_wsid, false);
        tabs.drawn(stray_wsid, true);
        tabs.reactor.track_test_window_server_info(stray_wsid, TABS, frame);
        tabs.reactor.handle_events(vec![
            Event::WindowServerHidden(first_wsid),
            Event::WindowServerAppeared(stray_wsid, space, SpaceEventKind::User),
            Event::WindowServerDestroyed(first_wsid, space, SpaceEventKind::User),
        ]);
        assert!(
            tabs.layout().iter().any(|(w, _)| *w == first),
            "the leaving tab is held while the newcomer is unnamed"
        );

        std::thread::sleep(std::time::Duration::from_millis(300));
        let mut info = make_window(2);
        info.frame = frame;
        info.sys_id = Some(stray_wsid);
        info.is_standard = false;
        tabs.reactor.discover_test_windows(TABS, vec![(stray, info)], vec![stray]);
        tabs.apps.simulate_until_quiet(&mut tabs.reactor);

        let layout = tabs.layout();
        assert!(
            layout.iter().all(|(w, _)| *w != first && *w != stray),
            "{layout:?}"
        );
        assert_eq!(layout.len(), 1);
    }

    /// Not a tab switch: a window ordered out and back in, as on a desktop
    /// switched away from and back, while another window of the app shares
    /// its frame.
    #[test]
    fn a_window_coming_back_is_not_a_tab_switch() {
        let mut tabs = Tabs::new(false);
        let first = WindowId::new(TABS, 1);
        let wsid = tabs.reactor.test_window_server_id(first);
        let before = tabs.layout();

        tabs.drawn(wsid, false);
        tabs.reactor.handle_event(Event::WindowServerHidden(wsid));
        tabs.drawn(wsid, true);
        tabs.reactor.handle_event(Event::WindowServerUnhidden(wsid));
        tabs.apps.simulate_until_quiet(&mut tabs.reactor);

        assert_eq!(tabs.layout(), before);
    }
}

mod mouse_follows_focus {
    use test_log::test;

    use super::*;

    fn two_apps_focused_on_first() -> (Apps, Reactor, WindowId, WindowId) {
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
        (apps, reactor, a, b)
    }

    /// Focus that changes because of a click — into a window, on another
    /// display's menu bar, to dismiss a popover — is the pointer's own doing.
    /// The pointer stays where the user put it, even far from the window.
    #[test]
    fn focus_change_right_after_a_click_does_not_warp() {
        crate::sys::event::set_key_pressed_since_mouse_up_override(Some(false));
        let (_apps, mut reactor, _a, b) = two_apps_focused_on_first();
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
        assert_eq!(reactor.main_window(), Some(b));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "a focus change that follows a click does not move the pointer"
        );
        crate::sys::event::set_key_pressed_since_mouse_up_override(None);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A click followed by a key press — triple-click a paragraph, cmd-tab
    /// to the other app — is a focus change the keyboard made. The click was
    /// merely recent, and the pointer goes where focus went.
    #[test]
    fn focus_change_from_the_keyboard_right_after_a_click_warps() {
        let (_apps, mut reactor, _a, b) = two_apps_focused_on_first();
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        crate::sys::event::set_key_pressed_since_mouse_up_override(Some(true));
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
        assert_eq!(reactor.main_window(), Some(b));
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(
            reactor.test_mouse_warps,
            vec![b_center],
            "a cmd-tab right after a click still takes the pointer along"
        );
        crate::sys::event::set_key_pressed_since_mouse_up_override(None);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A click on a Dock tile is a click, but it is the one that means "take
    /// me there": the pointer is on the Dock, and the window it summons is
    /// somewhere else entirely.
    #[test]
    fn focus_change_from_a_dock_click_warps() {
        let (_apps, mut reactor, _a, b) = two_apps_focused_on_first();
        crate::sys::window_server::set_pointer_over_dock_override(true);
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
        assert_eq!(reactor.main_window(), Some(b));
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(
            reactor.test_mouse_warps,
            vec![b_center],
            "a Dock click takes the pointer to the window it summoned"
        );
        crate::sys::window_server::set_pointer_over_dock_override(false);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Clicking the tile of the app that is already in front changes no
    /// focus at all, so nothing else in the reactor would move the pointer.
    /// The click still means "take me there".
    #[test]
    fn a_dock_click_on_the_app_already_in_front_warps() {
        let (_apps, mut reactor, a, _b) = two_apps_focused_on_first();
        reactor.app_manager.apps.get_mut(&1).unwrap().info.localized_name = Some("One".to_string());
        crate::sys::window_server::set_pointer_over_dock_override(true);
        crate::sys::axuielement::set_dock_application_tile_override(Some("One"));
        crate::sys::event::set_last_mouse_up_was_left_override(Some(true));

        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

        let a_center = reactor.live_frame_for(a).unwrap().mid();
        assert_eq!(
            reactor.test_mouse_warps,
            vec![a_center],
            "the tile of the front app still sends the pointer to its window"
        );
        crate::sys::event::set_last_mouse_up_was_left_override(None);
        crate::sys::axuielement::set_dock_application_tile_override(None);
        crate::sys::window_server::set_pointer_over_dock_override(false);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A stack, the Trash, and the right button all leave something open
    /// under the pointer. None of them is a request to go anywhere.
    #[test]
    fn a_dock_click_that_opens_something_under_the_pointer_does_not_warp() {
        let (_apps, mut reactor, _a, _b) = two_apps_focused_on_first();
        reactor.app_manager.apps.get_mut(&1).unwrap().info.localized_name = Some("One".to_string());
        crate::sys::window_server::set_pointer_over_dock_override(true);
        crate::sys::event::set_last_mouse_up_was_left_override(Some(true));

        // The Downloads stack: not an application tile, so no title at all.
        crate::sys::axuielement::set_dock_application_tile_override(None);
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "a stack opens a fan where the pointer is"
        );

        // The front app's own tile, right-clicked: a menu, not a request.
        crate::sys::axuielement::set_dock_application_tile_override(Some("One"));
        crate::sys::event::set_last_mouse_up_was_left_override(Some(false));
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "the right button opens a menu the pointer has to stay in"
        );

        crate::sys::event::set_last_mouse_up_was_left_override(None);
        crate::sys::axuielement::set_dock_application_tile_override(None);
        crate::sys::window_server::set_pointer_over_dock_override(false);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Dragging a file onto a tile activates the app the same way, with the
    /// button still down. Warping then would drop the file on the way.
    #[test]
    fn a_drag_onto_a_dock_tile_does_not_warp() {
        let (_apps, mut reactor, _a, b) = two_apps_focused_on_first();
        crate::sys::window_server::set_pointer_over_dock_override(true);
        crate::sys::event::set_mouse_state_override(Some(crate::sys::event::MouseState::Down));
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
        assert_eq!(reactor.main_window(), Some(b));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "a drag held over a Dock tile keeps the pointer"
        );
        crate::sys::event::set_mouse_state_override(None);
        crate::sys::window_server::set_pointer_over_dock_override(false);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Focus that leaves for something rift has no window for (a status-item
    /// popover, a menu) and comes straight back is the user finishing with
    /// that, not choosing the window again: no warp.
    #[test]
    fn focus_returning_from_a_windowless_app_does_not_warp() {
        let (mut apps, mut reactor, a, _b) = two_apps_focused_on_first();
        // A status-item app: activated, no windows at all.
        reactor.handle_events(apps.make_app_with_opts(3, Vec::new(), None, false, true));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(3));
        reactor.handle_event(Event::ApplicationActivated(3, Quiet::No));
        assert_eq!(reactor.main_window(), None);
        reactor.test_mouse_warps.clear();

        // The popover closes; focus falls back to where it was.
        reactor.handle_event(Event::ApplicationDeactivated(3));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::ApplicationActivated(1, Quiet::No));
        assert_eq!(reactor.main_window(), Some(a));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "focus coming back from a windowless app does not move the pointer"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A PDF opened from Finder: Preview, running with no windows, activates
    /// and the window server reports its new window focused a few
    /// milliseconds before rift has discovered it. There was no frame to aim
    /// at, the warp was dropped, and nothing tried again. It is paid once the
    /// window is known.
    #[test]
    fn a_window_focused_before_rift_discovers_it_warps_once_it_is_known() {
        // The double-click in Finder that opened it: well inside the click
        // grace, and no reason to keep the pointer on Finder.
        crate::sys::event::set_key_pressed_since_mouse_up_override(Some(false));
        let (mut apps, mut reactor, _a, _b) = two_apps_focused_on_first();
        reactor.handle_events(apps.make_app_with_opts(3, Vec::new(), None, false, true));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(3));
        reactor.handle_event(Event::ApplicationActivated(3, Quiet::No));
        assert_eq!(reactor.main_window(), None);
        reactor.test_mouse_warps.clear();

        let pdf = WindowId::new(3, 1);
        reactor.handle_event(Event::WindowServerFocusChanged(pdf, SpaceId::new(1)));
        assert!(reactor.test_mouse_warps.is_empty(), "nothing to aim at yet");

        reactor.handle_event(Event::WindowCreated(
            pdf,
            make_window(1),
            None,
            Some(MouseState::Up),
        ));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(reactor.main_window(), Some(pdf));
        let center = reactor.live_frame_for(pdf).unwrap().mid();
        assert_eq!(
            reactor.test_mouse_warps,
            vec![center],
            "the pointer follows once it can"
        );
        crate::sys::event::set_key_pressed_since_mouse_up_override(None);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Preview after its PDF is closed: the app stays in front with nothing to
    /// show, and macOS moves focus nowhere. Focus, and the pointer, go back to
    /// the window used before it -- even though a click closed the window.
    #[test]
    fn closing_an_apps_last_window_hands_focus_back() {
        crate::sys::event::set_key_pressed_since_mouse_up_override(Some(false));
        let (mut apps, mut reactor, a, _b) = two_apps_focused_on_first();
        let pdf = WindowId::new(3, 1);
        reactor.handle_events(apps.make_app_with_opts(3, make_windows(1), Some(pdf), false, true));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(3));
        reactor.handle_event(Event::ApplicationActivated(3, Quiet::No));
        assert_eq!(reactor.main_window(), Some(pdf));
        reactor.test_mouse_warps.clear();

        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        reactor.handle_event(Event::WindowDestroyed(pdf));

        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(a));
        let a_center = reactor.live_frame_for(a).unwrap().mid();
        assert_eq!(reactor.test_mouse_warps, vec![a_center]);
        crate::sys::event::set_key_pressed_since_mouse_up_override(None);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// An app with a window left gets focus on it from macOS; rift stays out.
    #[test]
    fn closing_one_of_an_apps_windows_leaves_focus_to_macos() {
        let (mut apps, mut reactor, _a, _b) = two_apps_focused_on_first();
        let first = WindowId::new(3, 1);
        reactor.handle_events(apps.make_app_with_opts(
            3,
            make_windows(2),
            Some(first),
            false,
            true,
        ));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(3));
        reactor.handle_event(Event::ApplicationActivated(3, Quiet::No));
        assert_eq!(reactor.main_window(), Some(first));
        reactor.test_mouse_warps.clear();

        reactor.handle_event(Event::WindowDestroyed(first));

        assert!(reactor.test_mouse_warps.is_empty());
        assert_ne!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(WindowId::new(1, 1))
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A window that gains focus by any route — here cmd-tab between apps,
    /// nothing rift did — pulls the pointer with it, floating or not, unless
    /// the pointer is already inside it.
    #[test]
    fn focus_change_not_caused_by_rift_warps_the_pointer_even_for_floating_windows() {
        let (mut apps, mut reactor) = test_context();
        reactor.config.settings.mouse_follows_focus = true;
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));

        let a = WindowId::new(1, 1);
        let b = WindowId::new(2, 1);
        let far_away = CGPoint::new(-5000., -5000.);
        crate::sys::window_server::set_cursor_location_override(Some(far_away));
        reactor.handle_events(apps.make_app_with_opts(1, make_windows(1), Some(a), true, true));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_events(apps.make_app_with_opts(2, make_windows(1), Some(b), false, true));
        apps.simulate_until_quiet(&mut reactor);
        // Both float: the pointer must follow regardless of window state.
        for window in [a, b] {
            reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, window));
            let _ = reactor.layout_manager.layout_engine.handle_command(
                &mut reactor.state.windows,
                Some(space),
                &[space],
                &crate::common::collections::HashMap::default(),
                LayoutCommand::ToggleWindowFloating,
            );
            assert!(reactor.layout_manager.layout_engine.is_window_floating(window));
        }
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(reactor.main_window(), Some(a));
        reactor.test_mouse_warps.clear();

        // cmd-tab to app 2.
        reactor.handle_event(Event::ApplicationDeactivated(1));
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::ApplicationActivated(2, Quiet::No));
        assert_eq!(reactor.main_window(), Some(b));
        // The warp aims at the window server's frame, not rift's record.
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(
            reactor.test_mouse_warps,
            vec![b_center],
            "the pointer follows to b"
        );

        // Back to app 1 by clicking in `a`: the pointer is already there.
        let a_center = reactor.live_frame_for(a).unwrap().mid();
        crate::sys::window_server::set_cursor_location_override(Some(a_center));
        reactor.test_mouse_warps.clear();
        reactor.handle_event(Event::ApplicationDeactivated(2));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::ApplicationActivated(1, Quiet::No));
        assert_eq!(reactor.main_window(), Some(a));
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "no warp when the pointer is already in the window"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Two displays, the pointer and the key window on the left one. Windows
    /// on both, the right one's remembered as that space's last focus.
    fn two_displays_focused_on_left() -> (Apps, Reactor, actor::Receiver<raise_manager::Event>) {
        let (mut apps, mut reactor) = test_context();
        let (raise_manager_tx, mut raise_manager_rx) = actor::channel();
        reactor.communication_manager.raise_manager_tx = raise_manager_tx;
        reactor.config.settings.mouse_follows_focus = true;
        // What the window server shows on each space, so the test does not
        // ask the real one: window 1 on space 1, window 2 on space 2, nothing
        // on space 3. The harness numbers window-server ids pid × 10000 + index.
        use crate::sys::window_server::set_space_window_list_for_space_override as show;
        show(1, Some(vec![10001]));
        show(2, Some(vec![10002]));
        show(3, Some(vec![]));
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        reactor.handle_event(space_state_event_with(
            vec![left, right],
            vec![Some(SpaceId::new(1)), Some(SpaceId::new(2))],
            |_| {},
        ));
        crate::sys::window_server::set_cursor_location_override(Some(left.mid()));

        let mut windows = make_windows(2);
        windows[1].frame.origin = CGPoint::new(1100., 100.);
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_events(apps.make_app_with_opts(
            1,
            windows,
            Some(WindowId::new(1, 1)),
            true,
            true,
        ));
        apps.simulate_until_quiet(&mut reactor);
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(
            SpaceId::new(2),
            WindowId::new(1, 2),
        ));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(
            SpaceId::new(1),
            WindowId::new(1, 1),
        ));
        assert_eq!(reactor.main_window(), Some(WindowId::new(1, 1)));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.test_mouse_warps.clear();
        (apps, reactor, raise_manager_rx)
    }

    /// The right display switches to `space`; the left keeps the pointer,
    /// the key window and the command space.
    fn switch_right_display_to(reactor: &mut Reactor, space: SpaceId) {
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        reactor.handle_event(space_state_event_with(
            vec![left, right],
            vec![Some(SpaceId::new(1)), Some(space)],
            |state| {
                state.command_space = Some(SpaceId::new(1));
                state.menu_bar_space = Some(SpaceId::new(1));
            },
        ));
    }

    /// A space switch on the other display activates nothing, so there is no
    /// focus change to follow. The switch is finished here: the space's last
    /// window is focused, and the pointer goes to it.
    #[test]
    fn a_space_switch_on_the_other_display_focuses_its_last_window_and_warps_there() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);

        switch_right_display_to(&mut reactor, SpaceId::new(3));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.test_mouse_warps.clear();
        switch_right_display_to(&mut reactor, SpaceId::new(2));
        let msg = raise_manager_rx.try_recv().expect("the switch focuses the space's window").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(
            focus_window,
            Some((b, Some(b_center))),
            "the window last used on the space is focused, with the pointer warped onto it"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A window that arrives on the other display with its frame still on
    /// the display it left -- sent there through the scripting addition, the
    /// window server not yet reporting the move -- is aimed at where the
    /// arrange puts it, not where it was: the pointer went to the middle of
    /// the display the window had left (focus-warps FO-02, FO-04).
    #[test]
    fn a_window_arriving_from_the_other_display_is_aimed_where_it_lands() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);
        switch_right_display_to(&mut reactor, SpaceId::new(3));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.test_mouse_warps.clear();
        // Still on the left display as far as rift has heard.
        let left_behind = CGRect::new(CGPoint::new(100., 100.), CGSize::new(300., 300.));
        reactor.state.windows.window_mut(b).unwrap().frame_monotonic = left_behind;

        switch_right_display_to(&mut reactor, SpaceId::new(2));
        let msg = raise_manager_rx.try_recv().expect("the switch focuses the space's window").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        assert_eq!(focus_window, Some((b, None)), "not aimed at where it was");
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        assert!(
            !reactor.test_mouse_warps.is_empty()
                && reactor.test_mouse_warps.iter().all(|point| right.contains(*point)),
            "aimed onto the right display, where it lands: {:?}",
            reactor.test_mouse_warps
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// The same switch as macOS reports it: the active-space notification
    /// invalidates the topology before the snapshot that shows the switch
    /// arrives, so that snapshot comes while refreshes are blocked. It is
    /// still a switch, and its arrival is still finished: the space's last
    /// window focused, the pointer warped onto it (focus-warps FO-02).
    #[test]
    fn a_switch_reported_after_its_notification_still_focuses_and_warps() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);

        switch_right_display_to(&mut reactor, SpaceId::new(3));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.test_mouse_warps.clear();
        reactor.handle_event(Event::TopologyInvalidated(next_test_topology_revision()));
        assert!(reactor.refreshes_blocked());
        switch_right_display_to(&mut reactor, SpaceId::new(2));
        let msg = raise_manager_rx.try_recv().expect("the switch focuses the space's window").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(focus_window, Some((b, Some(b_center))));
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Send a window to a desktop nobody is looking at, then switch to it
    /// yourself. That switch is on the key window's display, so it is
    /// macOS's to finish, and macOS brings forward whatever was frontmost
    /// there before -- never the window just sent. rift has the last word:
    /// the space change is reported after macOS's activation.
    #[test]
    fn arriving_on_a_desktop_focuses_the_window_sent_there() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        switch_right_display_to(&mut reactor, SpaceId::new(3));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.focus_warps.sent_to_space.insert(SpaceId::new(2), b);

        let show_left = |reactor: &mut Reactor, space: SpaceId| {
            reactor.handle_event(space_state_event_with(
                vec![left, right],
                vec![Some(space), Some(SpaceId::new(3))],
                |_| {},
            ));
        };
        show_left(&mut reactor, SpaceId::new(2));

        let msg = raise_manager_rx.try_recv().expect("the sent window is focused").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        assert_eq!(focus_window.map(|(wid, _)| wid), Some(b));

        // Arriving is what the record was for; the next visit is macOS's.
        show_left(&mut reactor, SpaceId::new(1));
        while raise_manager_rx.try_recv().is_ok() {}
        show_left(&mut reactor, SpaceId::new(2));
        assert!(raise_manager_rx.try_recv().is_err());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// macOS brings forward the app last in front on a desktop about 30ms
    /// after arriving, before the switch is even reported. The sent window
    /// is raised straight back, not after the report and the inventory it
    /// sets off -- which is what showed as a flicker of the other app.
    #[test]
    fn macos_activating_another_app_on_arrival_is_answered_at_once() {
        let (mut apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);
        switch_right_display_to(&mut reactor, SpaceId::new(3));
        reactor.handle_events(apps.make_app_with_opts(2, make_windows(1), None, false, true));
        apps.simulate_until_quiet(&mut reactor);
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.focus_warps.sent_to_space.insert(SpaceId::new(2), b);
        reactor.focus_warps.arriving_with_sent_window =
            Some((SpaceId::new(2), b, crate::sys::trace::now()));

        reactor.handle_event(Event::ApplicationGloballyActivated(2));

        let msg = raise_manager_rx.try_recv().expect("the sent window is raised").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        assert_eq!(focus_window.map(|(wid, _)| wid), Some(b));
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A window sent on somewhere else since is not on the desktop arrived
    /// at, so macOS's pick stands.
    #[test]
    fn arriving_leaves_focus_alone_when_the_sent_window_has_moved_on() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        switch_right_display_to(&mut reactor, SpaceId::new(2));
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.focus_warps.sent_to_space.insert(SpaceId::new(3), b);

        reactor.handle_event(space_state_event_with(
            vec![left, right],
            vec![Some(SpaceId::new(3)), Some(SpaceId::new(2))],
            |_| {},
        ));

        assert!(raise_manager_rx.try_recv().is_err());
        assert!(reactor.focus_warps.sent_to_space.is_empty());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// When the space has nothing rift knows of, the pointer still crosses
    /// over: to the middle of that display.
    #[test]
    fn a_space_switch_on_the_other_display_warps_to_its_centre_when_the_space_is_empty() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));

        switch_right_display_to(&mut reactor, SpaceId::new(3));

        assert_eq!(reactor.test_mouse_warps, vec![right.mid()]);
        assert!(
            raise_manager_rx.try_recv().is_err(),
            "nothing on the space, so nothing to focus"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// The pointer is already on the display that switched: a swipe there, or
    /// rift's own gesture fallback, which parks the pointer first. Nothing
    /// to bring over, and the focus stays with whatever macOS decides.
    #[test]
    fn a_space_switch_under_the_pointer_is_left_alone() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        crate::sys::window_server::set_cursor_location_override(Some(right.mid()));

        switch_right_display_to(&mut reactor, SpaceId::new(3));

        assert!(reactor.test_mouse_warps.is_empty());
        assert!(raise_manager_rx.try_recv().is_err());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// A switch on the display that holds the key window is macOS's to
    /// finish: it activates a window on the new space, and that activation
    /// is followed like any other. Doing it here too would fight it.
    #[test]
    fn a_space_switch_on_the_key_windows_display_is_left_to_macos() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        crate::sys::window_server::set_cursor_location_override(Some(right.mid()));
        let left = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));

        reactor.handle_event(space_state_event_with(
            vec![left, right],
            vec![Some(SpaceId::new(3)), Some(SpaceId::new(2))],
            |_| {},
        ));

        assert!(reactor.test_mouse_warps.is_empty());
        assert!(raise_manager_rx.try_recv().is_err());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// Clicking the Dock tile of an app whose window lives on another desktop
    /// makes macOS switch desktop by itself. The window server names the new
    /// key window straight away, but that window's own record only arrives
    /// with the next inventory — and in the gap rift cannot say which space it
    /// is on. That is the same "macOS's activation is on its way" case the
    /// check above means to stand down for, so it must not be confused with
    /// having no key window at all: arriving anyway raises whatever was last
    /// used on the space, over the app the user actually asked for.
    #[test]
    fn a_space_switch_is_left_alone_while_an_activation_is_still_in_flight() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();

        switch_right_display_to(&mut reactor, SpaceId::new(3));
        while raise_manager_rx.try_recv().is_ok() {}

        // An app comes forward owning a window rift has not admitted yet.
        let activating = WindowId::new(2, 1);
        reactor.handle_event(Event::ApplicationGloballyActivated(2));
        reactor.handle_event(Event::WindowServerFocusChanged(activating, SpaceId::new(2)));
        assert_eq!(
            reactor.main_window(),
            Some(activating),
            "the window server's focus stands in for the key window"
        );
        assert!(
            reactor.best_space_for_window_id(activating).is_none(),
            "and rift cannot place it yet, which is the race being guarded"
        );
        while raise_manager_rx.try_recv().is_ok() {}
        reactor.test_mouse_warps.clear();

        switch_right_display_to(&mut reactor, SpaceId::new(2));

        assert!(
            reactor.test_mouse_warps.is_empty(),
            "the pointer stays put while the activation lands"
        );
        assert!(
            raise_manager_rx.try_recv().is_err(),
            "the space's last window is not raised over the activating one"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// With the setting off, a cross-display switch changes nothing about
    /// where the pointer or the focus is.
    #[test]
    fn a_space_switch_on_the_other_display_does_nothing_when_the_setting_is_off() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        reactor.config.settings.mouse_follows_focus = false;

        switch_right_display_to(&mut reactor, SpaceId::new(3));

        assert!(reactor.test_mouse_warps.is_empty());
        assert!(raise_manager_rx.try_recv().is_err());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// `switch-to-space` naming a space the other display is already showing
    /// — the one desktop a laptop keeps beside an external, say — switches
    /// nothing at all, so no space change ever arrives to be followed.
    /// The command finishes here instead: the space's window is focused and
    /// the pointer goes to it.
    #[test]
    fn switching_to_a_space_the_other_display_already_shows_arrives_on_it() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();
        let b = WindowId::new(1, 2);

        reactor.commit_test(|reactor, changes| {
            reactor.arrive_on_already_shown_space(changes, SpaceId::new(2), None)
        });

        let msg = raise_manager_rx.try_recv().expect("the command focuses the space's window").1;
        let raise_manager::Event::RaiseRequest(RaiseRequest { focus_window, .. }) = msg else {
            panic!("unexpected raise manager event: {msg:?}");
        };
        let b_center = reactor.live_frame_for(b).unwrap().mid();
        assert_eq!(
            focus_window,
            Some((b, Some(b_center))),
            "the window last used on the space is focused, with the pointer warped onto it"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// The same command aimed at the space the user is already on has
    /// nothing to do: macOS is showing it on the display they are looking at.
    #[test]
    fn switching_to_the_space_already_under_the_user_arrives_nowhere() {
        let (_apps, mut reactor, mut raise_manager_rx) = two_displays_focused_on_left();

        reactor.commit_test(|reactor, changes| {
            reactor.arrive_on_already_shown_space(changes, SpaceId::new(1), None)
        });

        assert!(reactor.test_mouse_warps.is_empty());
        assert!(raise_manager_rx.try_recv().is_err());
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// An already-shown space with nothing on it takes the pointer to the
    /// middle of its display, the same as a switch that did change one.
    #[test]
    fn arriving_on_an_already_shown_empty_space_warps_to_its_display() {
        let (_apps, mut reactor, _raise_manager_rx) = two_displays_focused_on_left();
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        switch_right_display_to(&mut reactor, SpaceId::new(3));
        reactor.test_mouse_warps.clear();

        reactor.commit_test(|reactor, changes| {
            reactor.arrive_on_already_shown_space(changes, SpaceId::new(3), None)
        });

        assert_eq!(reactor.test_mouse_warps, vec![right.mid()]);
        crate::sys::window_server::set_cursor_location_override(None);
    }

    /// That centre warp is the pointer following focus, so it obeys the
    /// setting and stays put when the pointer is on that display already.
    #[test]
    fn arriving_on_an_already_shown_empty_space_leaves_the_pointer_alone() {
        let (_apps, mut reactor, _raise_manager_rx) = two_displays_focused_on_left();
        let right = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(1000., 1000.));
        switch_right_display_to(&mut reactor, SpaceId::new(3));
        reactor.test_mouse_warps.clear();
        reactor.config.settings.mouse_follows_focus = false;

        reactor.commit_test(|reactor, changes| {
            reactor.arrive_on_already_shown_space(changes, SpaceId::new(3), None)
        });
        assert!(reactor.test_mouse_warps.is_empty(), "the setting is off");

        reactor.config.settings.mouse_follows_focus = true;
        crate::sys::window_server::set_cursor_location_override(Some(right.mid()));
        reactor.commit_test(|reactor, changes| {
            reactor.arrive_on_already_shown_space(changes, SpaceId::new(3), None)
        });
        assert!(
            reactor.test_mouse_warps.is_empty(),
            "the pointer is on that display already"
        );
        crate::sys::window_server::set_cursor_location_override(None);
    }
}

/// Spotify closes its window by ordering it out and keeping it, so the window
/// server lists it on its desktop for as long as the app runs. Already hidden
/// when a wake gave it a tile back, it never sent the visibility change that
/// would take it out, and its tile stood empty beside the real windows.
mod hidden_but_tiled {
    use test_log::test;

    use super::*;
    use crate::sys::window_server::{
        set_visible_spaces_override, set_window_ordered_in_override, set_window_spaces_override,
        set_window_suitability_override,
    };

    const APP: pid_t = 94;

    struct Hidden {
        apps: Apps,
        reactor: Reactor,
        screen: CGRect,
        space: SpaceId,
        kept: WindowId,
        hidden: WindowId,
        wsid: WindowServerId,
        before: Vec<(WindowId, CGRect)>,
        state: TestWindowState,
    }

    impl Drop for Hidden {
        fn drop(&mut self) {
            set_window_ordered_in_override(self.wsid, None);
            set_window_spaces_override(self.wsid, None);
            set_window_suitability_override(self.wsid, None);
            set_visible_spaces_override(None);
        }
    }

    /// Two tiles; the second is ordered out on its own desktop and its app has
    /// stopped listing it.
    fn hidden(shown: Vec<u64>) -> Hidden {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, APP, make_windows(2));
        let (kept, hidden) = (WindowId::new(APP, 1), WindowId::new(APP, 2));
        let wsid = reactor.test_window_server_id(hidden);
        let before = test_layout(&mut reactor, space, screen);
        assert_eq!(before.len(), 2);

        set_window_spaces_override(wsid, Some(vec![space.get()]));
        set_window_suitability_override(wsid, Some(true));
        set_window_ordered_in_override(wsid, Some(false));
        set_visible_spaces_override(Some(shown));
        let state = apps.windows.remove(&hidden).expect("hidden window");
        Hidden {
            apps,
            reactor,
            screen,
            space,
            kept,
            hidden,
            wsid,
            before,
            state,
        }
    }

    impl Hidden {
        fn inventory(&mut self) {
            self.reactor.discover_test_windows(APP, vec![], vec![self.kept]);
            self.apps.simulate_until_quiet(&mut self.reactor);
        }

        fn tiled(&mut self) -> bool {
            has_window_in_layout(&mut self.reactor, self.space, self.screen, self.hidden)
        }
    }

    #[test]
    fn a_hidden_window_left_out_of_its_apps_inventory_loses_its_tile() {
        let mut h = hidden(vec![1]);
        h.inventory();

        assert!(
            !h.tiled(),
            "{:?}",
            test_layout(&mut h.reactor, h.space, h.screen)
        );
        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen).len(), 1);
        assert!(
            h.reactor.state.windows.contains_window(h.hidden),
            "the window is only hidden, so its record is kept"
        );
    }

    #[test]
    fn it_comes_back_to_its_place_when_shown_again() {
        let mut h = hidden(vec![1]);
        h.inventory();
        assert!(!h.tiled());

        h.apps.windows.insert(h.hidden, h.state.clone());
        set_window_ordered_in_override(h.wsid, Some(true));
        h.reactor.handle_event(Event::WindowServerUnhidden(h.wsid));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen), h.before);
    }

    /// Switching desktops orders the old desktop's windows out before rift
    /// hears of the switch, and an inventory then omits them as well. Only
    /// the window server's own answer on what is shown can tell the two apart.
    #[test]
    fn a_desktop_the_window_server_is_not_showing_is_left_alone() {
        let mut h = hidden(vec![2]);
        h.inventory();

        assert!(h.tiled());
    }

    /// Calendar's popover, ordered out for hours and re-announced on its
    /// desktop by a display change, held a tile beside Zen (2026-10-09). Its
    /// app still lists it, so no inventory takes it out; showing the desktop
    /// does.
    #[test]
    fn a_ghost_its_app_still_lists_loses_its_tile_when_its_desktop_is_shown() {
        let mut h = hidden(vec![1]);
        h.apps.windows.insert(h.hidden, h.state.clone());
        // Away to another desktop and back.
        h.reactor
            .handle_event(space_state_event(vec![h.screen], vec![Some(SpaceId::new(2))]));
        h.reactor.handle_event(space_state_event(vec![h.screen], vec![Some(h.space)]));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(
            !h.tiled(),
            "{:?}",
            test_layout(&mut h.reactor, h.space, h.screen)
        );
        assert!(h.reactor.state.windows.contains_window(h.hidden));
    }

    /// DaVinci Resolve left a hidden window on its native fullscreen desktop,
    /// and it held a tile on another display's desktop beside Zen
    /// (2026-10-09). Where the window server lists a hidden window does not
    /// matter: its tile is empty either way.
    #[test]
    fn a_ghost_listed_on_another_desktop_loses_its_tile_too() {
        let mut h = hidden(vec![1]);
        set_window_spaces_override(h.wsid, Some(vec![9]));
        h.apps.windows.insert(h.hidden, h.state.clone());
        // Away to another desktop and back.
        h.reactor
            .handle_event(space_state_event(vec![h.screen], vec![Some(SpaceId::new(2))]));
        h.reactor.handle_event(space_state_event(vec![h.screen], vec![Some(h.space)]));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(
            !h.tiled(),
            "{:?}",
            test_layout(&mut h.reactor, h.space, h.screen)
        );
    }

    #[test]
    fn a_window_drawn_keeps_its_tile_when_its_desktop_is_shown() {
        let mut h = hidden(vec![1]);
        set_window_ordered_in_override(h.wsid, Some(true));
        h.apps.windows.insert(h.hidden, h.state.clone());
        // Away to another desktop and back.
        h.reactor
            .handle_event(space_state_event(vec![h.screen], vec![Some(SpaceId::new(2))]));
        h.reactor.handle_event(space_state_event(vec![h.screen], vec![Some(h.space)]));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(h.tiled());
    }

    #[test]
    fn a_window_still_drawn_keeps_its_tile() {
        let mut h = hidden(vec![1]);
        set_window_ordered_in_override(h.wsid, Some(true));
        h.inventory();

        assert!(h.tiled());
    }

    /// No desktop switch and no inventory: the ghost is in the tree by some
    /// route nobody has named yet. The arrange is where every route ends, so
    /// that is where it loses its tile.
    #[test]
    fn a_ghost_loses_its_tile_at_the_next_arrange_whatever_put_it_there() {
        let mut h = hidden(vec![1]);
        assert!(h.tiled(), "precondition: nothing has looked at it yet");

        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(
            !h.tiled(),
            "{:?}",
            test_layout(&mut h.reactor, h.space, h.screen)
        );
        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen).len(), 1);
        assert!(h.reactor.state.windows.contains_window(h.hidden));
    }

    #[test]
    fn an_arrange_leaves_a_drawn_window_alone() {
        let mut h = hidden(vec![1]);
        set_window_ordered_in_override(h.wsid, Some(true));

        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(h.tiled());
        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen), h.before);
    }

    /// A ghost the arrange took out goes back to its place when its app
    /// shows the window again, as one untiled any other way does.
    #[test]
    fn a_ghost_untiled_by_an_arrange_comes_back_when_shown_again() {
        let mut h = hidden(vec![1]);
        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);
        assert!(!h.tiled());

        h.apps.windows.insert(h.hidden, h.state.clone());
        set_window_ordered_in_override(h.wsid, Some(true));
        h.reactor.handle_event(Event::WindowServerUnhidden(h.wsid));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen), h.before);
    }

    /// Spotify's closed window and Google Drive's hidden one, untiled from
    /// desktop 1, came back beside Zen and ChatGPT at every bsp/stack toggle
    /// (2026-10-15); a drag onto one of the empty slots then filed Zen in
    /// another desktop's tree.
    #[test]
    fn a_layout_toggle_does_not_bring_a_ghost_back() {
        let mut h = hidden(vec![1]);
        h.inventory();
        assert!(!h.tiled(), "precondition: untiled");

        for _ in 0..3 {
            h.reactor.handle_test_layout_command(LayoutCommand::ToggleWorkspaceLayout(vec![
                LayoutMode::Bsp,
                LayoutMode::Stack,
            ]));
            h.apps.simulate_until_quiet(&mut h.reactor);
            assert!(
                !h.tiled(),
                "{:?}",
                test_layout(&mut h.reactor, h.space, h.screen)
            );
        }
    }

    /// Decision 14 of the v0.8.6 sync: the ghost is set aside, not untiled.
    /// Its leaf stays where it was, taking no geometry, so the window that
    /// comes back -- Spotify's, reopened from the Dock -- is in its own slot.
    #[test]
    fn a_ghost_is_set_aside_with_its_leaf_kept() {
        let mut h = hidden(vec![1]);
        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(!h.tiled());
        let engine = &h.reactor.layout_manager.layout_engine;
        assert!(
            engine.windows_on_space_in_layout_order(h.space).contains(&h.hidden),
            "the ghost's leaf is kept, set aside"
        );
        assert!(
            !engine.is_window_tiled(h.hidden),
            "and it does not read as tiled"
        );
        assert!(h.reactor.state.windows.is_held_as_ghost(h.hidden));
    }

    /// The window server orders a ghost in on another desktop than the one
    /// whose tree holds it. Switching desktops orders the arriving desktop's
    /// windows in before rift hears of the switch (FS-05), so which desktop
    /// is shown is the window server's to say: the window is moved to that
    /// desktop, not resumed in a tree on one it is not drawn on.
    #[test]
    fn a_ghost_ordered_in_on_another_desktop_goes_with_it() {
        let mut h = hidden(vec![1]);
        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);
        assert!(!h.tiled());

        let elsewhere = SpaceId::new(2);
        h.apps.windows.insert(h.hidden, h.state.clone());
        set_window_spaces_override(h.wsid, Some(vec![elsewhere.get()]));
        set_window_ordered_in_override(h.wsid, Some(true));
        h.reactor.handle_event(Event::WindowServerUnhidden(h.wsid));
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert!(!h.tiled(), "no tile on a desktop the window is not on");
        assert!(
            !h.reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(h.space)
                .contains(&h.hidden),
            "nor a leaf"
        );
        assert_eq!(h.reactor.assigned_space_for_window_id(h.hidden), Some(elsewhere));
        assert!(!h.reactor.state.windows.is_held_as_ghost(h.hidden));
    }

    /// An order-in is dropped while the displays are changing, so a held
    /// ghost the window server is drawing again is let go at the next
    /// arrange even if nothing said so.
    #[test]
    fn a_ghost_drawn_again_unannounced_is_back_at_the_next_arrange() {
        let mut h = hidden(vec![1]);
        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);
        assert!(!h.tiled());

        h.apps.windows.insert(h.hidden, h.state.clone());
        set_window_ordered_in_override(h.wsid, Some(true));
        h.reactor.arrange_test(false, None);
        h.apps.simulate_until_quiet(&mut h.reactor);

        assert_eq!(test_layout(&mut h.reactor, h.space, h.screen), h.before);
    }
}

/// The halo the float toggle shows also marks a window opening straight into
/// the tree, so an app rule tiling it on arrival is visibly rift's doing.
mod halo_on_open {
    use test_log::test;

    use super::*;
    use crate::actor::tile_halo::Event as HaloEvent;
    use crate::common::config::AppWorkspaceRule;
    use crate::ui::tile_halo::HaloKind;

    fn space() -> SpaceId { SpaceId::new(1) }

    /// The test's own process: the one pid whose start time the kernel is sure
    /// to give, so a reactor dated to the epoch sees it as launched since.
    fn launched_pid() -> pid_t { std::process::id() as pid_t }

    /// A reactor with the halo on and its flashes captured, showing one
    /// desktop, with an app running and its first window already found. That
    /// app is pid 1, which predates any reactor, or with
    /// `launched_since_start` one launched after the reactor started.
    fn reactor_watching_halo(
        app_rules: Vec<AppWorkspaceRule>,
        launched_since_start: bool,
    ) -> (Reactor, crate::actor::Receiver<HaloEvent>) {
        let settings = crate::common::config::VirtualWorkspaceSettings {
            app_rules,
            ..Default::default()
        };
        let (mut apps, mut reactor) =
            (Apps::new(), test_reactor_with_workspace_settings(&settings));
        reactor.config.virtual_workspaces = settings;
        reactor.config.settings.ui.tile_halo.enabled = true;
        let pid = if launched_since_start {
            reactor.halo.started_at = std::time::UNIX_EPOCH;
            launched_pid()
        } else {
            1
        };
        let (tx, rx) = crate::actor::channel();
        reactor.communication_manager.tile_halo_tx = Some(tx);
        reactor.handle_event(space_state_event(
            vec![CGRect::new(CGPoint::ZERO, CGSize::new(1000., 1000.))],
            vec![Some(space())],
        ));
        reactor.handle_events(apps.make_app(pid, make_windows(1)));
        (reactor, rx)
    }

    /// The frames of every tile flash sent so far.
    fn tile_flashes(rx: &mut crate::actor::Receiver<HaloEvent>) -> Vec<CGRect> {
        let mut frames = Vec::new();
        while let Ok((_span, event)) = rx.try_recv() {
            if let HaloEvent::Flash {
                frame,
                kind: HaloKind::Tiled { .. },
                ..
            } = event
            {
                frames.push(frame);
            }
        }
        frames
    }

    fn open_window(reactor: &mut Reactor, idx: u32) -> WindowId {
        let wid = WindowId::new(1, idx);
        reactor.handle_event(Event::WindowCreated(
            wid,
            make_window(idx as usize),
            None,
            Some(MouseState::Up),
        ));
        wid
    }

    /// Floats everything app 1 opens except the window titled `Window2`: the
    /// shape of a float-by-default config with one app's window tiled.
    fn float_all_but_window2() -> Vec<AppWorkspaceRule> {
        vec![
            AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                floating: true,
                ..Default::default()
            },
            AppWorkspaceRule {
                app_id: Some("com.testapp1".into()),
                title_substring: Some("Window2".into()),
                floating: false,
                ..Default::default()
            },
        ]
    }

    #[test]
    fn a_window_a_rule_tiles_on_arrival_flashes_on_its_tile() {
        let (mut reactor, mut rx) = reactor_watching_halo(float_all_but_window2(), false);
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());

        let wid = open_window(&mut reactor, 2);

        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wid));
        let target = reactor.state.windows.window(wid).expect("window").frame_monotonic;
        assert_eq!(
            tile_flashes(&mut rx),
            vec![target],
            "one ring, on the frame the layout gave the window, not where it opened"
        );
    }

    #[test]
    fn a_window_a_rule_floats_on_arrival_does_not_flash() {
        let (mut reactor, mut rx) = reactor_watching_halo(float_all_but_window2(), false);

        let wid = open_window(&mut reactor, 3);

        assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());
    }

    /// Windows of an app that was already running when rift started are found,
    /// not opened: a restart of rift must not flash every tile on screen.
    #[test]
    fn windows_found_at_discovery_do_not_flash() {
        let (reactor, mut rx) = reactor_watching_halo(Vec::new(), false);

        assert!(reactor.layout_manager.layout_engine.is_window_tiled(WindowId::new(1, 1)));
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());
    }

    /// An app launched after rift started has often opened its window before
    /// its actor first looks, so the window arrives with the launch rather
    /// than as a creation. It is just as new.
    #[test]
    fn the_first_window_of_an_app_launched_since_start_flashes() {
        let (reactor, mut rx) = reactor_watching_halo(Vec::new(), true);

        let wid = WindowId::new(launched_pid(), 1);
        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wid));
        let target = reactor.state.windows.window(wid).expect("window").frame_monotonic;
        assert_eq!(tile_flashes(&mut rx), vec![target]);
    }

    #[test]
    fn a_window_flashes_once_however_often_the_layout_sees_it() {
        let (mut reactor, mut rx) = reactor_watching_halo(Vec::new(), false);
        let wid = open_window(&mut reactor, 2);
        assert_eq!(tile_flashes(&mut rx).len(), 1);

        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wid));
        // The removal lets the record go too; back as any window comes back.
        reactor.assign_test_window_to_active_workspace(space(), wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space(), wid));

        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wid));
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());
    }

    #[test]
    fn on_open_off_keeps_arrivals_quiet() {
        let (mut reactor, mut rx) = reactor_watching_halo(Vec::new(), false);
        reactor.config.settings.ui.tile_halo.on_open = false;

        let wid = open_window(&mut reactor, 2);

        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wid));
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());
    }

    /// A display change hands windows fresh accessibility elements, which
    /// arrive as creations of windows the window server already had.
    #[test]
    fn a_new_element_for_a_known_window_server_window_does_not_flash() {
        let (mut reactor, mut rx) = reactor_watching_halo(Vec::new(), false);
        let known = WindowId::new(1, 1);
        let wsid = reactor.state.windows.window(known).and_then(|w| w.info.sys_id).expect("wsid");

        let mut info = make_window(1);
        info.sys_id = Some(wsid);
        let replacement = WindowId::new(1, 7);
        reactor.handle_event(Event::WindowCreated(
            replacement,
            info,
            None,
            Some(MouseState::Up),
        ));

        assert!(!reactor.halo.opened_windows.contains_key(&replacement));
        assert_eq!(tile_flashes(&mut rx), Vec::<CGRect>::new());
    }
}

/// Upstream's participation replaced the snapshots these were written
/// against (port 6 of the v0.8.6 sync), and the tests that pin behaviour run
/// on it: a window back from fullscreen in its exact slot, beside its old
/// neighbour when the tree changed, a command given meanwhile not undone, a
/// fullscreen neighbour kept fullscreen, and a slot that moves with its
/// desktop.
///
/// The rest wait for other ports, gated one by one. The modifier-resize pair
/// (DR-19) is port 8's; it shares this module's fixture and nothing else. The
/// held-arrange four (DC) and the seven that pin how a slot behaves across a
/// display change -- kept from before the shuffle (FS-06), surviving a restore
/// that could not place its window and a trip home (FS-07), sent back with a
/// window macOS carried across displays (FS-09) -- are port 9's: the plan
/// makes them display-record rules on suspended leaves, and the record and its
/// aftercare are not ported yet.
mod fullscreen_slots {
    use test_log::test;

    use super::*;

    fn bsp_reactor_with_three_tiled()
    -> (Reactor, CGRect, SpaceId, [WindowId; 3], [WindowServerId; 3]) {
        let mut reactor = Reactor::new_for_test(LayoutEngine::new(
            &crate::common::config::VirtualWorkspaceSettings::default(),
            &crate::common::config::LayoutSettings {
                mode: LayoutMode::Bsp,
                ..crate::common::config::LayoutSettings::default()
            },
        ));
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let workspace = reactor.test_workspace(space, 0);
        let mut wids = [WindowId::new(1, 1); 3];
        let mut wsids = [WindowServerId::new(0); 3];
        for i in 0..3 {
            let wid = WindowId::new(1, i as u32 + 1);
            let wsid = WindowServerId::new(100 + i as u32 + 1);
            reactor.add_test_window(
                wid,
                wsid,
                Some(space),
                CGRect::new(CGPoint::new(10., 10.), CGSize::new(600., 400.)),
            );
            reactor.state.windows.window_mut(wid).unwrap().info.bundle_id =
                Some("com.test.app".to_string());
            assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
            reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
            wids[i] = wid;
            wsids[i] = wsid;
        }
        (reactor, screen, space, wids, wsids)
    }

    fn press_and_drag(reactor: &mut Reactor, wsid: WindowServerId, at: CGPoint, dx: f64) {
        reactor.handle_event(Event::ModifierMouseDown {
            button: crate::actor::drag::MouseButton::Right,
            point: at,
            action: crate::common::config::MouseDragAction::Resize,
            window: Some(wsid),
        });
        reactor.handle_event(Event::DragMotion(crate::actor::drag::DragMotion {
            point: CGPoint::new(at.x + dx, at.y),
        }));
    }

    fn laid_out(reactor: &mut Reactor, space: SpaceId) -> Vec<(WindowId, CGRect)> {
        let screen = reactor.space_state.screen_by_space(space).unwrap().frame;
        test_layout(reactor, space, screen)
    }

    /// A tiled window's edge against the screen cannot move, and the layout
    /// took a drag of it out of the opposite edge, the opposite way: pressed
    /// in the right half of the rightmost window, a drag to the left moved its
    /// left edge right. The press takes the edge that can move instead, and
    /// that edge follows the pointer (DR-19).
    #[test]
    fn a_press_beside_the_screen_edge_moves_the_edge_that_can_follow_the_pointer() {
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before = laid_out(&mut reactor, space);
        let (i, frame) = (0..3)
            .map(|i| (i, before.iter().find(|(w, _)| *w == wids[i]).unwrap().1))
            .max_by(|a, b| a.1.max().x.partial_cmp(&b.1.max().x).unwrap())
            .unwrap();
        let at = CGPoint::new(frame.max().x - 20.0, frame.mid().y);

        press_and_drag(&mut reactor, wsids[i], at, -100.0);

        let after = laid_out(&mut reactor, space);
        let moved = after.iter().find(|(w, _)| *w == wids[i]).unwrap().1;
        assert!(
            moved.min().x < frame.min().x - 50.0,
            "the pointer went left and the window's left edge did not follow it: {frame:?} -> {moved:?}"
        );
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Right));
    }

    /// With a neighbour on the side it chose, the press keeps that edge.
    #[test]
    fn a_press_beside_a_neighbour_keeps_the_edge_it_chose() {
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before = laid_out(&mut reactor, space);
        let (i, frame) = (0..3)
            .map(|i| (i, before.iter().find(|(w, _)| *w == wids[i]).unwrap().1))
            .min_by(|a, b| a.1.min().x.partial_cmp(&b.1.min().x).unwrap())
            .unwrap();
        let at = CGPoint::new(frame.max().x - 20.0, frame.mid().y);

        press_and_drag(&mut reactor, wsids[i], at, -100.0);

        let after = laid_out(&mut reactor, space);
        let moved = after.iter().find(|(w, _)| *w == wids[i]).unwrap().1;
        assert!(
            moved.max().x < frame.max().x - 50.0 && (moved.min().x - frame.min().x).abs() < 1.0,
            "the right edge should have followed the pointer left: {frame:?} -> {moved:?}"
        );
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Right));
    }

    fn fullscreen_space(space: SpaceId) -> SpaceId { SpaceId::new(0x400000000 + space.get()) }

    /// Where `a` sits relative to `b`: sign of the x and y offsets.
    fn relation(layout: &[(WindowId, CGRect)], a: WindowId, b: WindowId) -> (i8, i8) {
        let frame =
            |w: WindowId| layout.iter().find(|(wid, _)| *wid == w).map(|(_, f)| *f).unwrap();
        let (fa, fb) = (frame(a), frame(b));
        (
            (fa.origin.x - fb.origin.x).signum() as i8,
            (fa.origin.y - fb.origin.y).signum() as i8,
        )
    }

    /// A command given while a window is away is not undone by its return. On
    /// the fork a slot was a snapshot of the whole layout: in the VM a
    /// TextEdit's, recorded at a plug, was restored a few seconds after Safari
    /// had been made fullscreen, and put Safari back in its tile; the next
    /// toggle then made it fullscreen again instead of ending it
    /// (`fullscreen-across-churn`, FS-08). Under participation the leaf never
    /// leaves the tree, so there is nothing older to go back to.
    #[test]
    fn a_slot_older_than_a_layout_command_does_not_undo_it() {
        let (mut reactor, screen, space, wids, _wsids) = bsp_reactor_with_three_tiled();
        let (away, other) = (wids[0], wids[1]);
        reactor.handle_event(Event::WindowMinimized(away));
        assert!(!has_window_in_layout(&mut reactor, space, screen, away));

        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, other));
        reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);
        let fullscreen = |reactor: &mut Reactor| {
            test_layout(reactor, space, screen)
                .into_iter()
                .find(|(w, _)| *w == other)
                .is_some_and(|(_, frame)| frame.size.width >= screen.size.width - 1.0)
        };
        assert!(
            fullscreen(&mut reactor),
            "the command must take, or this tests nothing"
        );

        reactor.handle_event(Event::WindowDeminiaturized(away));

        assert!(has_window_in_layout(&mut reactor, space, screen, away));
        assert!(
            fullscreen(&mut reactor),
            "the window's return undid the fullscreen made since"
        );
    }

    /// A window joining the layout beside a fullscreen one leaves it
    /// fullscreen. The split rebuilt the fullscreen window's leaf as a fresh,
    /// unfullscreened one, so any window arriving while another was
    /// fullscreen -- a new one, or one coming back after a replug -- took the
    /// fullscreen away (FS-11).
    #[test]
    fn a_window_joining_beside_a_fullscreen_one_leaves_it_fullscreen() {
        let (mut reactor, screen, space, wids, _wsids) = bsp_reactor_with_three_tiled();
        let (away, other) = (wids[0], wids[1]);
        reactor.handle_test_layout_event(LayoutEvent::WindowRemovedPreserveFloating(away));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, other));
        reactor.handle_test_layout_command(LayoutCommand::ToggleFullscreen);

        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, away));

        let frame = test_layout(&mut reactor, space, screen)
            .into_iter()
            .find(|(w, _)| *w == other)
            .map(|(_, frame)| frame);
        assert_eq!(frame, Some(screen), "the fullscreen window lost its fullscreen");
    }

    /// The three tiles on the first of two displays, and the window server
    /// saying `w` is now on the second display's desktop, as a display change
    /// carries a window there `since` after it last moved windows for one.
    /// Returns that desktop.
    fn carried_to_the_other_display(
        reactor: &mut Reactor,
        space: SpaceId,
        wids: [WindowId; 3],
        wsids: [WindowServerId; 3],
        w: usize,
        since: std::time::Duration,
    ) -> SpaceId {
        let elsewhere = SpaceId::new(48);
        let frames = vec![
            CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.)),
            CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1440., 900.)),
        ];
        reactor.handle_event(space_state_event(frames.clone(), vec![
            Some(space),
            Some(elsewhere),
        ]));
        assert!(reactor.layout_manager.layout_engine.is_window_tiled(wids[w]));
        crate::sys::window_server::set_window_spaces_override(
            wsids[w],
            Some(vec![elsewhere.get()]),
        );
        crate::sys::display_churn::set_since_windows_last_moved(Some(since));
        reactor.handle_event(space_state_event_with(
            frames,
            vec![Some(space), Some(elsewhere)],
            |state| {
                state.membership_complete = true;
                for (i, wsid) in wsids.iter().enumerate() {
                    state
                        .active_window_spaces
                        .insert(*wsid, if i == w { elsewhere } else { space });
                }
            },
        ));
        elsewhere
    }

    fn uncarry(wsid: WindowServerId) {
        crate::sys::display_churn::set_since_windows_last_moved(None);
        crate::sys::window_server::set_window_spaces_override(wsid, None);
    }

    /// A window macOS carried to another display's desktop during a display
    /// change is sent back, and keeps its slot: as the external became main, a
    /// TextEdit whose frame now lay in the other display's half of the
    /// arrangement was moved to that display's desktop (FS-09). On the fork a
    /// slot was a snapshot kept to reinstate; under participation upstream
    /// took the window out of its tree to follow the window server, so the
    /// window is held in its leaf instead and the window server is asked to
    /// put it back.
    #[test]
    fn a_window_macos_moved_across_displays_mid_change_is_sent_back_to_its_slot() {
        use crate::sys::scripting_addition::test_hooks as sa;
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let order = reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(space);
        sa::set_available(true);
        let moves_before = sa::window_moves().len();

        carried_to_the_other_display(
            &mut reactor,
            space,
            wids,
            wsids,
            1,
            std::time::Duration::from_millis(500),
        );

        let moves = sa::window_moves()[moves_before..].to_vec();
        sa::set_available(false);
        uncarry(wsids[1]);
        assert!(
            moves.contains(&(wsids[1].as_u32(), space.get())),
            "the window was left on the other display: {moves:?}"
        );
        assert_eq!(reactor.assigned_space_for_window_id(wids[1]), Some(space));
        assert_eq!(
            reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(space),
            order,
            "the window kept its leaf where it was"
        );
    }

    /// Sent back as the window server's word arrives, not only when something
    /// later asks for the slot: a display made main moved a window to the
    /// other display's desktop, rift tiled it there, and since it stayed
    /// visible nothing ever reported it "ordered in" (`become-main`, FS-09).
    #[test]
    fn a_window_carried_across_displays_is_sent_back_as_its_slot_is_taken() {
        use crate::sys::scripting_addition::test_hooks as sa;
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        sa::set_available(true);
        let moves_before = sa::window_moves().len();

        let elsewhere = carried_to_the_other_display(
            &mut reactor,
            space,
            wids,
            wsids,
            1,
            std::time::Duration::from_millis(500),
        );

        let moves = sa::window_moves()[moves_before..].to_vec();
        sa::set_available(false);
        uncarry(wsids[1]);
        assert_eq!(
            moves,
            vec![(wsids[1].as_u32(), space.get())],
            "sent back once, at the snapshot that carried it"
        );
        assert!(
            !reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(elsewhere)
                .contains(&wids[1]),
            "and not tiled on the other display meanwhile"
        );
    }

    /// Nor does an arrival's record, once its pass is done, stop it: macOS
    /// carried a laptop window onto the external a beat after the arrival's
    /// repair, and with the record standing nothing sent it back
    /// (`plain-replug`).
    #[test]
    fn a_window_carried_onto_an_arriving_display_after_its_repair_is_sent_back() {
        use crate::sys::scripting_addition::test_hooks as sa;
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        reactor.display_archive.record =
            Some(super::display_record::DisplayRecord::settled_arrival_for_test());
        sa::set_available(true);
        let moves_before = sa::window_moves().len();

        carried_to_the_other_display(
            &mut reactor,
            space,
            wids,
            wsids,
            1,
            std::time::Duration::from_millis(300),
        );

        let moves = sa::window_moves()[moves_before..].to_vec();
        sa::set_available(false);
        uncarry(wsids[1]);
        assert!(
            moves.contains(&(wsids[1].as_u32(), space.get())),
            "the window was left on the arriving display: {moves:?}"
        );
    }

    /// But not a window the user moved after the change: a drop or a command
    /// since then may have put it on the other display on purpose.
    #[test]
    fn a_window_the_user_moved_after_a_display_change_is_not_sent_back() {
        use crate::sys::scripting_addition::test_hooks as sa;
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_secs(3),
        ));
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        sa::set_available(true);
        let moves_before = sa::window_moves().len();

        let elsewhere = carried_to_the_other_display(
            &mut reactor,
            space,
            wids,
            wsids,
            1,
            std::time::Duration::from_secs(3),
        );

        let moves = sa::window_moves()[moves_before..].to_vec();
        sa::set_available(false);
        uncarry(wsids[1]);
        assert!(
            !moves.iter().any(|(id, _)| *id == wsids[1].as_u32()),
            "a window the user moved was sent back: {moves:?}"
        );
        assert_eq!(
            reactor.assigned_space_for_window_id(wids[1]),
            Some(elsewhere),
            "it is where the user put it"
        );
    }

    /// An arrange laid out for a display the window server has already moved
    /// writes nothing. macOS moves windows for a display change a beat before
    /// rift hears of it; an arrange in that beat wrote the laptop's windows at
    /// the laptop's old coordinates -- a float below the bottom of the screen,
    /// left as a sliver in the corner (`commute`).
    #[test]
    fn an_arrange_for_a_display_that_has_moved_writes_nothing() {
        let (mut reactor, screen, _space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before: Vec<_> = wsids
            .iter()
            .map(|wsid| reactor.transaction_manager.get_target_frame(*wsid))
            .collect();
        let mut moved = std::collections::HashMap::default();
        moved.insert(
            0u32,
            CGRect::new(
                CGPoint::new(1000., 1440.),
                CGSize::new(screen.size.width, screen.size.height),
            ),
        );
        crate::sys::screen::set_live_display_bounds_override(Some(moved));
        // A window leaves, so the arrange it brings would move the other two.
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wids[0]));
        let _ = reactor.arrange_test(false, None);
        crate::sys::screen::set_live_display_bounds_override(None);
        let during: Vec<_> = wsids
            .iter()
            .map(|wsid| reactor.transaction_manager.get_target_frame(*wsid))
            .collect();
        assert_eq!(
            before[1..],
            during[1..],
            "frames were written for a display that has moved"
        );

        // Once the display is where rift thinks, the same arrange goes ahead.
        let _ = reactor.arrange_test(false, None);
        let after: Vec<_> = wsids
            .iter()
            .map(|wsid| reactor.transaction_manager.get_target_frame(*wsid))
            .collect();
        assert_ne!(before[1..], after[1..], "the arrange never went ahead");
    }

    /// A desktop the window server has already moved to another display is
    /// not laid out for the screen it left: written at that screen's
    /// coordinates, a window landed on the desktop the screen was showing and
    /// stayed there, left behind by its own desktop (`desktop-to-home-monitor`;
    /// Eric's first seam report).
    #[test]
    fn an_arrange_for_a_desktop_moved_to_another_display_writes_nothing() {
        use crate::sys::screen::{ManagedDisplaySpaces, set_managed_display_spaces_override};
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before = reactor.transaction_manager.get_target_frame(wsids[1]);
        set_managed_display_spaces_override(Some(vec![
            ManagedDisplaySpaces {
                display_uuid: "test-display-0".into(),
                spaces: vec![],
            },
            ManagedDisplaySpaces {
                display_uuid: "a-monitor".into(),
                spaces: vec![space],
            },
        ]));
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wids[0]));
        let _ = reactor.arrange_test(false, None);
        let during = reactor.transaction_manager.get_target_frame(wsids[1]);

        set_managed_display_spaces_override(Some(vec![ManagedDisplaySpaces {
            display_uuid: "test-display-0".into(),
            spaces: vec![space],
        }]));
        let _ = reactor.arrange_test(false, None);
        let after = reactor.transaction_manager.get_target_frame(wsids[1]);
        set_managed_display_spaces_override(None);

        assert_eq!(
            before, during,
            "frames were written for a desktop that had left the screen"
        );
        assert_ne!(
            before, after,
            "the arrange never went ahead once the desktop was back"
        );
    }

    /// A held arrange is run again: the display change does not always bring
    /// one of its own, and a desktop held with nothing else to arrange it
    /// kept two windows on top of a tile for ten seconds
    /// (`rearranged-while-attached`).
    #[test]
    fn a_held_arrange_is_run_again() {
        let (mut reactor, screen, _space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before = reactor.transaction_manager.get_target_frame(wsids[1]);
        let mut moved = std::collections::HashMap::default();
        moved.insert(
            0u32,
            CGRect::new(
                CGPoint::new(1000., 1440.),
                CGSize::new(screen.size.width, screen.size.height),
            ),
        );
        crate::sys::screen::set_live_display_bounds_override(Some(moved));
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wids[0]));
        crate::sys::screen::set_live_display_bounds_override(None);
        assert_eq!(before, reactor.transaction_manager.get_target_frame(wsids[1]));

        // The display is where rift thinks now; nothing else happens but the
        // retry.
        reactor.handle_event(Event::ArrangeAfterDisplayMoved);
        assert_ne!(
            before,
            reactor.transaction_manager.get_target_frame(wsids[1]),
            "the held arrange was never run again"
        );
        assert!(!reactor.display_archive.rearrange_scheduled);
    }

    /// But not for good: a record that never catches up would otherwise leave
    /// the display unmanaged.
    #[test]
    fn a_display_that_goes_on_disagreeing_is_arranged_anyway() {
        let (mut reactor, screen, _space, wids, wsids) = bsp_reactor_with_three_tiled();
        let before = reactor.transaction_manager.get_target_frame(wsids[1]);
        let mut moved = std::collections::HashMap::default();
        moved.insert(
            0u32,
            CGRect::new(
                CGPoint::new(1000., 1440.),
                CGSize::new(screen.size.width, screen.size.height),
            ),
        );
        crate::sys::screen::set_live_display_bounds_override(Some(moved));
        reactor
            .display_archive
            .display_disagreement
            .insert(0, crate::sys::trace::now() - std::time::Duration::from_secs(3));
        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wids[0]));
        crate::sys::screen::set_live_display_bounds_override(None);
        assert_ne!(
            before,
            reactor.transaction_manager.get_target_frame(wsids[1]),
            "a disagreement older than the grace still held the arrange"
        );
    }

    /// A window rift is sending home keeps its slot there. Aftercare sends a
    /// window macOS put on the wrong desktop back to its own; seen on the
    /// wrong one meanwhile, it was filed there, and came home to no slot and
    /// was appended at the end (`plain-replug`: two windows swapped, FS-07).
    /// No display change is under way, so only the send holds it.
    #[test]
    fn a_window_being_sent_home_keeps_its_slot_there() {
        let (mut reactor, _screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let order = reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(space);
        let mut aftercare = crate::actor::reactor::display_record::Aftercare::for_test(
            [(wids[1], space)].into_iter().collect(),
        );
        aftercare.sent.insert(wids[1], space);
        reactor.display_archive.aftercare = Some(aftercare);

        carried_to_the_other_display(
            &mut reactor,
            space,
            wids,
            wsids,
            1,
            std::time::Duration::from_secs(60),
        );
        uncarry(wsids[1]);

        assert_eq!(
            reactor.assigned_space_for_window_id(wids[1]),
            Some(space),
            "seen on the desktop macOS dropped it on, it was filed there on its way home"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(space),
            order
        );
    }

    /// A display change can hand the desktop a window left a new id while the
    /// window is away. On the fork the slot was keyed on the desktop and was
    /// never told: the window came home to the new id, did not match, and came
    /// back without its slot being used at all
    /// (`native-fullscreen-across-churn`, FS-06). The leaf is in the
    /// desktop's tree now, and goes where the tree goes.
    #[test]
    fn a_slot_follows_its_desktop_to_a_new_id() {
        let (mut reactor, screen, space, wids, wsids) = bsp_reactor_with_three_tiled();
        let (w, wsid) = (wids[0], wsids[0]);
        let before = test_layout(&mut reactor, space, screen);
        window_server_appeared(
            &mut reactor,
            wsid,
            fullscreen_space(space),
            SpaceEventKind::Fullscreen,
        );
        assert!(!has_window_in_layout(&mut reactor, space, screen, w));

        let renumbered = SpaceId::new(77);
        reactor.layout_manager.layout_engine.remap_space(
            &mut reactor.state.windows,
            space,
            renumbered,
        );
        reactor.handle_event(space_state_event(vec![screen], vec![Some(renumbered)]));
        assert!(
            reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(renumbered)
                .contains(&w),
            "the leaf stayed on the desktop's old id"
        );

        window_server_appeared(&mut reactor, wsid, renumbered, SpaceEventKind::User);
        assert_eq!(
            test_layout(&mut reactor, renumbered, screen),
            before,
            "back in its slot on the desktop's new id"
        );
    }

    #[test]
    fn exit_puts_the_window_back_exactly_when_nothing_changed() {
        let (mut reactor, screen, space, [w1, w2, w3], [_, wsid2, _]) =
            bsp_reactor_with_three_tiled();
        // Make the tree non-default: w3 moves next to w1, and a split is resized.
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, w3));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::MoveNode(Direction::Left),
        );
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, w2));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::ResizeWindowGrow(crate::layout_engine::ResizeOrientation::Horizontal),
        );
        let before = test_layout(&mut reactor, space, screen);
        assert_eq!(before.len(), 3);

        window_server_appeared(
            &mut reactor,
            wsid2,
            fullscreen_space(space),
            SpaceEventKind::Fullscreen,
        );
        assert!(!has_window_in_layout(&mut reactor, space, screen, w2));
        assert_eq!(test_layout(&mut reactor, space, screen).len(), 2);

        window_server_appeared(&mut reactor, wsid2, space, SpaceEventKind::User);
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            before,
            "structure, order and ratios must come back exactly"
        );
        let _ = (w1, w3);
    }

    /// The tree changes while the window is away: the user closes a window
    /// that is not its neighbour. On the fork the snapshot no longer matched,
    /// and the window was re-anchored beside its old neighbour from a reading
    /// of its slot (FS-01). Its leaf never left, so it is simply there.
    #[test]
    fn exit_re_anchors_beside_the_old_neighbour_when_the_tree_changed() {
        let (mut reactor, screen, space, [w1, w2, w3], [_, wsid2, _]) =
            bsp_reactor_with_three_tiled();
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, w3));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::MoveNode(Direction::Left),
        );
        let before = test_layout(&mut reactor, space, screen);
        let order = reactor.layout_manager.layout_engine.windows_on_space_in_layout_order(space);
        let at = order.iter().position(|w| *w == w2).expect("w2 is in the tree");
        let neighbour = if at > 0 { order[at - 1] } else { order[at + 1] };
        let relation_before = relation(&before, w2, neighbour);

        window_server_appeared(
            &mut reactor,
            wsid2,
            fullscreen_space(space),
            SpaceEventKind::Fullscreen,
        );
        // Meanwhile the user closes a window that is not the neighbour.
        let closed = if neighbour == w1 { w3 } else { w1 };
        reactor.handle_event(Event::WindowDestroyed(closed));
        assert_eq!(test_layout(&mut reactor, space, screen).len(), 1);

        window_server_appeared(&mut reactor, wsid2, space, SpaceEventKind::User);
        let after = test_layout(&mut reactor, space, screen);
        assert_eq!(
            after.len(),
            2,
            "the closed window stays closed; the edit is kept"
        );
        assert!(after.iter().any(|(wid, _)| *wid == w2));
        assert_eq!(
            relation(&after, w2, neighbour),
            relation_before,
            "the window returns to the same side of its old neighbour"
        );
    }
}

/// Where floats are laid out and left: the drop and seam rules (port 8), and
/// the display record's float rescue (DC-48, DC-49), the minted desktops it
/// retires (DC-22) and the stale-cache look again (DC-42).
mod floating_placement {
    use test_log::test;

    use super::*;

    /// A placement rift intends is laid out once; when the app answers with
    /// a different frame, the window is left where the app put it -- not
    /// re-placed forever (DR-10). On the merged reactor the frame a float is
    /// laid out at follows the window server before every arrange; a size the
    /// app refuses is LE-05's, asked once more and then learnt.
    #[test]
    fn a_placement_the_app_answers_differently_is_not_reissued() {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(1));
        let wid = WindowId::new(1, 1);
        let wsid = reactor.test_window_server_id(wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, wid));
        reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        apps.simulate_until_quiet(&mut reactor);
        assert!(reactor.layout_manager.layout_engine.is_window_floating(wid));
        let workspace = reactor.state.windows.workspace_for_window(wid).unwrap();
        let writes = |apps: &mut Apps| {
            apps.requests()
                .into_iter()
                .filter_map(|request| match request {
                    Request::SetWindowFrames(frames, ..) => {
                        frames.into_iter().find(|(w, _)| *w == wid).map(|(_, f)| f)
                    }
                    _ => None,
                })
                .collect::<Vec<_>>()
        };

        let wanted = CGRect::new(CGPoint::new(420., 250.), CGSize::new(600., 400.));
        reactor
            .layout_manager
            .layout_engine
            .store_floating_position(workspace, wid, wanted);
        let _ = writes(&mut apps);
        let _ = reactor.arrange_test(false, Some(space));
        assert_eq!(writes(&mut apps), vec![wanted], "the intent is laid out");
        let _ = reactor.arrange_test(false, Some(space));
        assert!(
            writes(&mut apps).is_empty(),
            "and held while the app has not answered"
        );

        // The app answers with its own idea of where the window goes.
        let answered = CGRect::new(CGPoint::new(380., 200.), wanted.size);
        let txid = reactor.transaction_manager.get_last_sent_txid(wsid);
        crate::sys::window_server::set_live_frame_override(wsid, Some(answered));
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            answered,
            Some(txid),
            Requested(true),
            Some(MouseState::Up),
        ));
        for _ in 0..2 {
            let _ = reactor.arrange_test(false, Some(space));
        }
        crate::sys::window_server::set_live_frame_override(wsid, None);
        assert!(writes(&mut apps).is_empty(), "the placement is not issued again");

        // And wherever it goes next is where it stays.
        let moved = CGRect::new(CGPoint::new(50., 50.), CGSize::new(900., 400.));
        reactor.handle_event(Event::WindowFrameChanged(
            wid,
            moved,
            None,
            Requested(false),
            Some(MouseState::Up),
        ));
        let _ = reactor.arrange_test(false, Some(space));
        assert!(
            writes(&mut apps).iter().all(|frame| frame.same_as(moved)),
            "not pulled back to the placement"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.get_floating_position(workspace, wid),
            Some(moved),
            "the stored frame followed the window"
        );
    }

    fn floating_window_on_one_screen() -> (Reactor, SpaceId, WindowId, WindowServerId, CGRect) {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let wid = WindowId::new(1, 1);
        let wsid = WindowServerId::new(101);
        let frame = CGRect::new(CGPoint::new(200., 200.), CGSize::new(600., 400.));
        reactor.add_test_window(wid, wsid, Some(space), frame);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.layout_manager.layout_engine.mark_window_floating(wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        (reactor, space, wid, wsid, screen)
    }

    fn tiled_window_on_one_screen() -> (Reactor, SpaceId, WindowServerId, CGRect) {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let wid = WindowId::new(1, 1);
        let wsid = WindowServerId::new(101);
        let frame = CGRect::new(CGPoint::new(200., 200.), CGSize::new(600., 400.));
        reactor.add_test_window(wid, wsid, Some(space), frame);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        assert!(
            reactor.transaction_manager.get_target_frame(wsid).is_some(),
            "laid out"
        );
        (reactor, space, wsid, screen)
    }

    /// A write still awaiting its answer is not sent twice -- but when the
    /// window is found out of place meanwhile, rift looks again once the
    /// write has had its second (`fast-churn`: macOS undid the write, and
    /// every arrange skipped the window as already requested until none came).
    #[test]
    fn a_tile_out_of_place_with_its_write_pending_is_looked_at_again() {
        let (mut reactor, space, wsid, screen) = tiled_window_on_one_screen();
        let tile = reactor.transaction_manager.get_target_frame(wsid).unwrap();
        // Written just now, not yet answered.
        let cascaded = CGRect::new(CGPoint::new(142., 63.), CGSize::new(656., 422.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(cascaded));
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_secs(1),
        ));
        let before = reactor.transaction_manager.get_last_sent_txid(wsid);
        // An ordinary arrange of the desktop. Upstream's own after a display
        // change rewrites every frame regardless; any other skips a window
        // whose write is still pending.
        let _ = (space, screen);
        let _ = reactor.arrange_test(false, Some(space));
        assert_eq!(
            reactor.transaction_manager.get_last_sent_txid(wsid),
            before,
            "a write still awaiting its answer was sent twice"
        );
        assert!(
            reactor.display_archive.rearrange_scheduled,
            "nothing will look at the window again"
        );

        // The second passes and the window is still where macOS put it.
        reactor
            .transaction_manager
            .backdate_target(wsid, std::time::Duration::from_secs(2));
        reactor.handle_event(Event::ArrangeAfterDisplayMoved);
        crate::sys::display_churn::set_since_windows_last_moved(None);
        crate::sys::window_server::set_live_frame_override(wsid, None);
        assert_ne!(reactor.transaction_manager.get_last_sent_txid(wsid), before);
        assert_eq!(reactor.transaction_manager.get_target_frame(wsid), Some(tile));
    }

    /// A monitor unplugged or moved leaves a float that straddled onto it
    /// where it was, a sliver showing at the laptop's edge (Eric: "windows
    /// nearly outside the viewport when connecting the monitor back in";
    /// `clamshell`: a Finder window 96% off screen). rift brings it back onto
    /// the display it overlaps most.
    #[test]
    fn a_float_a_display_change_left_off_screen_is_brought_back() {
        let (mut reactor, space, _wid, wsid, screen) = floating_window_on_one_screen();
        let stranded = CGRect::new(CGPoint::new(1400., 250.), CGSize::new(920., 436.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(stranded));
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_secs(1),
        ));
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        crate::sys::display_churn::set_since_windows_last_moved(None);
        crate::sys::window_server::set_live_frame_override(wsid, None);

        let target = reactor.transaction_manager.get_target_frame(wsid).expect("a frame written");
        assert!(
            target.origin.x >= screen.origin.x
                && target.max().x <= screen.max().x
                && target.origin.y >= screen.origin.y
                && target.max().y <= screen.max().y,
            "not brought fully onto the screen: {target:?}"
        );
        assert_eq!(target.size, stranded.size);
    }

    /// Brought back onto the screen showing its own desktop, not whichever it
    /// overlaps most: a frame on the other display carries the window to that
    /// display's desktop, away from the windows it belongs with (`commute`: a
    /// floating TextEdit moved to the home monitor's desktop).
    #[test]
    fn a_rescued_float_comes_back_to_its_own_desktops_screen() {
        let (mut reactor, space, _wid, wsid, screen) = floating_window_on_one_screen();
        let other = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(1920., 1080.));
        let other_space = SpaceId::new(2);
        // Mostly over the other screen, a sliver on its own.
        let stranded = CGRect::new(CGPoint::new(1400., 250.), CGSize::new(920., 436.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(stranded));
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_secs(1),
        ));
        reactor.handle_event(space_state_event(vec![screen, other], vec![
            Some(space),
            Some(other_space),
        ]));
        crate::sys::display_churn::set_since_windows_last_moved(None);
        crate::sys::window_server::set_live_frame_override(wsid, None);

        let target = reactor.transaction_manager.get_target_frame(wsid).expect("a frame written");
        assert!(
            target.max().x <= screen.max().x && target.origin.x >= screen.origin.x,
            "brought onto the other display instead of its own: {target:?}"
        );
    }

    /// Outside a display change a window off screen is where someone put it.
    #[test]
    fn a_float_parked_off_screen_without_a_display_change_is_left() {
        let (mut reactor, space, _wid, wsid, screen) = floating_window_on_one_screen();
        let parked = CGRect::new(CGPoint::new(1400., 250.), CGSize::new(920., 436.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(parked));
        crate::sys::display_churn::set_since_windows_last_moved(None);
        let before = reactor.transaction_manager.get_target_frame(wsid);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        crate::sys::window_server::set_live_frame_override(wsid, None);
        assert_eq!(reactor.transaction_manager.get_target_frame(wsid), before);
    }

    /// A float mostly on screen after a display change is left where it is.
    #[test]
    fn a_float_still_mostly_on_screen_is_left() {
        let (mut reactor, space, _wid, wsid, screen) = floating_window_on_one_screen();
        let mostly = CGRect::new(CGPoint::new(1000., 250.), CGSize::new(600., 400.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(mostly));
        crate::sys::display_churn::set_since_windows_last_moved(Some(
            std::time::Duration::from_secs(1),
        ));
        let before = reactor.transaction_manager.get_target_frame(wsid);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        crate::sys::display_churn::set_since_windows_last_moved(None);
        crate::sys::window_server::set_live_frame_override(wsid, None);
        assert_eq!(reactor.transaction_manager.get_target_frame(wsid), before);
    }

    /// Plugging the LG in minted a blank desktop for it and another the laptop
    /// was switched to; after the user moved their desktops onto the LG both
    /// were left, empty, on either display (2026-09-30). Each goes once it is
    /// empty, unshown and not its display's only desktop -- the LG's only when
    /// the user has given the LG a desktop of their own and switched to it.
    #[test]
    fn blank_desktops_minted_for_a_plug_go_once_nothing_needs_them() {
        use crate::sys::scripting_addition::test_hooks as sa;
        sa::set_available(true);
        let mut reactor = test_reactor();
        let laptop = CGRect::new(CGPoint::new(-1453., 688.), CGSize::new(1453., 948.));
        let lg = CGRect::new(CGPoint::new(0., 31.), CGSize::new(2560., 1409.));
        let (own3, own4, minted42, minted43) = (
            SpaceId::new(3),
            SpaceId::new(4),
            SpaceId::new(42),
            SpaceId::new(43),
        );
        let ids = |laptop_ids: Vec<SpaceId>, lg_ids: Vec<SpaceId>| {
            [
                ("test-display-0".to_string(), laptop_ids),
                ("test-display-1".to_string(), lg_ids),
            ]
            .into_iter()
            .collect::<HashMap<_, _>>()
        };
        let now = crate::sys::trace::now();
        reactor.display_archive.litter.push((minted42, now));
        reactor.display_archive.litter.push((minted43, now));

        // Just after the plug: the laptop back on its own desktop, the LG on
        // the only one it has.
        reactor.handle_event(space_state_event_with(
            vec![laptop, lg],
            vec![Some(own3), Some(minted43)],
            |state| state.display_space_ids = ids(vec![minted42, own3, own4], vec![minted43]),
        ));
        assert_eq!(
            sa::space_destroys(),
            vec![minted42.get()],
            "the laptop's blank one goes"
        );
        assert!(
            reactor.display_archive.litter.iter().any(|(s, _)| *s == minted43),
            "the LG's only desktop was given up on"
        );

        // The user drags desktop 4 onto the LG and switches to it.
        reactor.handle_event(space_state_event_with(
            vec![laptop, lg],
            vec![Some(own3), Some(own4)],
            |state| state.display_space_ids = ids(vec![own3], vec![own4, minted43]),
        ));
        assert_eq!(sa::space_destroys(), vec![minted42.get(), minted43.get()]);
        assert!(reactor.display_archive.litter.is_empty());
    }

    /// A second monitor joining the first had macOS mint two blank desktops on
    /// the laptop (2026-10-09). Only an arrival with one display already here
    /// used to note them, so they were left for the user to delete by hand.
    /// Any change of displays notes what it minted.
    #[test]
    fn blank_desktops_minted_when_a_second_monitor_joins_go() {
        use crate::sys::scripting_addition::test_hooks as sa;
        sa::set_available(true);
        let mut reactor = test_reactor();
        let laptop = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1453., 948.));
        let dell = CGRect::new(CGPoint::new(1453., 0.), CGSize::new(2560., 1409.));
        let (own3, own4, dell10, small20, minted30, minted31) = (
            SpaceId::new(3),
            SpaceId::new(4),
            SpaceId::new(10),
            SpaceId::new(20),
            SpaceId::new(30),
            SpaceId::new(31),
        );
        reactor.handle_event(space_state_event_with(
            vec![laptop, dell],
            vec![Some(own3), Some(dell10)],
            |state| {
                state.display_space_ids = [
                    ("test-display-0".to_string(), vec![own3, own4]),
                    ("test-display-1".to_string(), vec![dell10]),
                ]
                .into_iter()
                .collect()
            },
        ));
        assert!(sa::space_destroys().is_empty());

        // The second monitor: SkyLight lists it, and the laptop's two new
        // desktops, before the display list has a screen for it.
        reactor.handle_event(space_state_event_with(
            vec![laptop, dell],
            vec![Some(own3), Some(dell10)],
            |state| {
                state.display_space_ids = [
                    ("test-display-0".to_string(), vec![
                        own3, own4, minted31, minted30,
                    ]),
                    ("test-display-1".to_string(), vec![dell10]),
                    ("test-display-2".to_string(), vec![small20]),
                ]
                .into_iter()
                .collect()
            },
        ));
        assert_eq!(sa::space_destroys(), vec![minted30.get(), minted31.get()]);
        assert!(
            reactor.display_archive.litter.iter().any(|(s, _)| *s == small20),
            "the new monitor's only desktop stays"
        );
    }

    /// A desktop the user makes with the displays unchanged is theirs.
    #[test]
    fn a_desktop_made_with_the_displays_unchanged_is_left() {
        use crate::sys::scripting_addition::test_hooks as sa;
        sa::set_available(true);
        let mut reactor = test_reactor();
        let laptop = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let (own, made) = (SpaceId::new(3), SpaceId::new(42));
        let ids = |spaces: Vec<SpaceId>| {
            [("test-display-0".to_string(), spaces)].into_iter().collect::<HashMap<_, _>>()
        };
        reactor.handle_event(space_state_event_with(vec![laptop], vec![Some(own)], |state| {
            state.display_space_ids = ids(vec![own])
        }));
        reactor.handle_event(space_state_event_with(vec![laptop], vec![Some(own)], |state| {
            state.display_space_ids = ids(vec![own, made])
        }));
        assert!(sa::space_destroys().is_empty());
        assert!(reactor.display_archive.litter.is_empty());
    }

    /// A blank desktop a display is showing is never destroyed: Dock does not
    /// survive it. It waits for the switch away.
    #[test]
    fn a_blank_minted_desktop_on_screen_waits_for_the_switch_away() {
        use crate::sys::scripting_addition::test_hooks as sa;
        sa::set_available(true);
        let mut reactor = test_reactor();
        let laptop = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let (own, minted) = (SpaceId::new(3), SpaceId::new(42));
        let ids = |spaces: Vec<SpaceId>| {
            [("test-display-0".to_string(), spaces)].into_iter().collect::<HashMap<_, _>>()
        };
        reactor.display_archive.litter.push((minted, crate::sys::trace::now()));
        reactor.handle_event(space_state_event_with(
            vec![laptop],
            vec![Some(minted)],
            |state| state.display_space_ids = ids(vec![minted, own]),
        ));
        assert!(sa::space_destroys().is_empty());
        reactor.handle_event(space_state_event_with(vec![laptop], vec![Some(own)], |state| {
            state.display_space_ids = ids(vec![minted, own])
        }));
        assert_eq!(sa::space_destroys(), vec![minted.get()]);
    }

    /// The float fixture's desktop listed on a laptop beside a monitor that
    /// shows desktop 3, then carried to the monitor -- as dragging it there in
    /// Mission Control does -- with `shown` deciding whether the monitor
    /// switches to it. Returns the monitor's frame.
    fn move_float_desktop_to_monitor(
        reactor: &mut Reactor,
        laptop: CGRect,
        space: SpaceId,
        shown: bool,
    ) -> CGRect {
        let monitor = float_desktop_beside_a_monitor(reactor, laptop, space);
        carry_float_desktop_to_monitor(reactor, laptop, monitor, space, shown);
        monitor
    }

    fn float_desktop_ids(
        laptop_ids: Vec<SpaceId>,
        monitor_ids: Vec<SpaceId>,
    ) -> HashMap<String, Vec<SpaceId>> {
        [
            ("test-display-0".to_string(), laptop_ids),
            ("test-display-1".to_string(), monitor_ids),
        ]
        .into_iter()
        .collect()
    }

    /// The laptop showing the float's desktop, with a monitor beside it.
    /// Returns the monitor's frame.
    fn float_desktop_beside_a_monitor(
        reactor: &mut Reactor,
        laptop: CGRect,
        space: SpaceId,
    ) -> CGRect {
        let monitor = CGRect::new(CGPoint::new(1440., 0.), CGSize::new(2560., 1440.));
        let other = SpaceId::new(3);
        reactor.handle_event(space_state_event_with(
            vec![laptop, monitor],
            vec![Some(space), Some(other)],
            |state| state.display_space_ids = float_desktop_ids(vec![space], vec![other]),
        ));
        monitor
    }

    /// The float's desktop goes to the monitor, as a Mission Control drag
    /// does, with `shown` deciding whether the monitor switches to it.
    fn carry_float_desktop_to_monitor(
        reactor: &mut Reactor,
        laptop: CGRect,
        monitor: CGRect,
        space: SpaceId,
        shown: bool,
    ) {
        let (other, fresh) = (SpaceId::new(3), SpaceId::new(2));
        reactor.handle_event(space_state_event_with(
            vec![laptop, monitor],
            vec![Some(fresh), Some(if shown { space } else { other })],
            |state| state.display_space_ids = float_desktop_ids(vec![fresh], vec![other, space]),
        ));
    }

    /// A desktop carried to another display has its windows placed by macOS,
    /// often hanging off the far edge (2026-09-29: a desktop dragged onto the
    /// LG in Mission Control left Obsidian at x=2520 of 2560, Preview a third
    /// off). Nobody chose those frames, so a float only partly off screen is
    /// brought fully back too -- not only one that is almost gone.
    #[test]
    fn a_float_on_a_desktop_moved_to_another_display_is_brought_fully_on_screen() {
        let (mut reactor, space, _wid, wsid, laptop) = floating_window_on_one_screen();
        crate::sys::display_churn::set_since_windows_last_moved(None);
        // A third of it past the monitor's right edge.
        let overhanging = CGRect::new(CGPoint::new(3600., 30.), CGSize::new(600., 400.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(overhanging));
        let monitor = move_float_desktop_to_monitor(&mut reactor, laptop, space, true);
        crate::sys::window_server::set_live_frame_override(wsid, None);

        let target = reactor.transaction_manager.get_target_frame(wsid).expect("a frame written");
        assert!(
            target.origin.x >= monitor.origin.x
                && target.max().x <= monitor.max().x
                && target.origin.y >= monitor.origin.y
                && target.max().y <= monitor.max().y,
            "not brought fully onto the monitor: {target:?}"
        );
        assert_eq!(target.size, overhanging.size);
        assert_eq!(
            target.origin.y, overhanging.origin.y,
            "moved further than it had to"
        );
    }

    /// A hidden desktop is not written to. Its windows are brought back when
    /// a display shows it, however much later that is.
    #[test]
    fn a_moved_desktops_floats_wait_until_it_is_shown() {
        let (mut reactor, space, _wid, wsid, laptop) = floating_window_on_one_screen();
        crate::sys::display_churn::set_since_windows_last_moved(None);
        let monitor = float_desktop_beside_a_monitor(&mut reactor, laptop, space);
        // Where macOS puts it as the desktop goes.
        let overhanging = CGRect::new(CGPoint::new(3600., 30.), CGSize::new(600., 400.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(overhanging));
        let before = reactor.transaction_manager.get_target_frame(wsid);
        carry_float_desktop_to_monitor(&mut reactor, laptop, monitor, space, false);
        assert_eq!(
            reactor.transaction_manager.get_target_frame(wsid),
            before,
            "wrote to a window on a desktop no display shows"
        );

        reactor.handle_event(space_state_event_with(
            vec![laptop, monitor],
            vec![Some(SpaceId::new(2)), Some(space)],
            |state| {
                state.display_space_ids = [
                    ("test-display-0".to_string(), vec![SpaceId::new(2)]),
                    ("test-display-1".to_string(), vec![SpaceId::new(3), space]),
                ]
                .into_iter()
                .collect()
            },
        ));
        crate::sys::window_server::set_live_frame_override(wsid, None);
        let target = reactor.transaction_manager.get_target_frame(wsid).expect("a frame written");
        assert!(
            target.max().x <= monitor.max().x,
            "left hanging off the edge: {target:?}"
        );
    }

    /// Once a moved desktop has been on screen a while, its windows are where
    /// they will stay, and one the user then parks half off an edge stays.
    #[test]
    fn a_float_parked_off_an_edge_after_the_move_settled_is_left() {
        let (mut reactor, space, _wid, wsid, laptop) = floating_window_on_one_screen();
        crate::sys::display_churn::set_since_windows_last_moved(None);
        let monitor = move_float_desktop_to_monitor(&mut reactor, laptop, space, true);
        let settled = std::time::Instant::now() - std::time::Duration::from_secs(5);
        reactor.display_archive.desktops_moved.insert(space, (settled, Some(settled)));

        let parked = CGRect::new(CGPoint::new(3600., 30.), CGSize::new(600., 400.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(parked));
        let before = reactor.transaction_manager.get_target_frame(wsid);
        reactor.handle_event(space_state_event_with(
            vec![laptop, monitor],
            vec![Some(SpaceId::new(2)), Some(space)],
            |state| {
                state.display_space_ids = [
                    ("test-display-0".to_string(), vec![SpaceId::new(2)]),
                    ("test-display-1".to_string(), vec![SpaceId::new(3), space]),
                ]
                .into_iter()
                .collect()
            },
        ));
        crate::sys::window_server::set_live_frame_override(wsid, None);
        assert_eq!(reactor.transaction_manager.get_target_frame(wsid), before);
        assert!(
            reactor.display_archive.desktops_moved.is_empty(),
            "a settled move was kept"
        );
    }

    /// A drop is an observation, not an intent. Storing the drop frame with
    /// a placement intent made the drop-arrange lay the float at the frame
    /// the *server* reported at release — stale during a tab-bar drag,
    /// whose AX reports outrun the server frame — snapping the window back
    /// out of the user's hands (snapping.trace). On the merged drag model the
    /// session's frame can lag the same way; the drop takes where the window
    /// is (DR-10).
    #[test]
    fn a_drop_follows_the_float_instead_of_replacing_it() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let wid = WindowId::new(1, 1);
        let drag_origin = CGRect::new(CGPoint::new(570., 350.), CGSize::new(300., 200.));
        reactor.add_test_window(wid, WindowServerId::new(101), Some(space), drag_origin);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.layout_manager.layout_engine.mark_window_floating(wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));

        // The drag: the session's last noted frame lags at the origin (the
        // server never saw the tab-drag move), while the app's own reports
        // carried the window to where the user dropped it.
        reactor.ensure_active_drag(wid, &drag_origin);
        let dropped_at = CGRect::new(CGPoint::new(1000., 600.), CGSize::new(300., 200.));
        if let Some(window) = reactor.state.windows.window_mut(wid) {
            window.frame_monotonic = dropped_at;
        }
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

        // The drop-arrange lays the float where it actually is, not at the
        // stale frame the session had.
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
                |q| reactor.state.windows.window(q).map(|w| w.frame_monotonic),
                &[screen],
                None,
                false,
            )
            .into_iter()
            .find(|(w, _)| *w == wid)
            .map(|(_, f)| f);
        assert_eq!(
            placed,
            Some(dropped_at),
            "the float is laid out where the user left it"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.get_floating_position(workspace, wid),
            Some(dropped_at),
            "and the stored position followed"
        );
    }

    /// A float dropped straddling the display seam is finished onto the
    /// display under the pointer. macOS does not let a programmatically
    /// moved window rest across the seam ("Displays have Separate Spaces")
    /// and relocates it to a display of its own choosing — the "random"
    /// snap on releasing a tab-bar drag near the seam (snap4/snap5.trace).
    #[test]
    fn a_seam_straddling_drop_is_finished_onto_the_pointer_display() {
        let mut reactor = test_reactor();
        let top = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let bottom = CGRect::new(CGPoint::new(100., 900.), CGSize::new(1512., 948.));
        let space = SpaceId::new(1);
        let space2 = SpaceId::new(2);
        reactor.handle_event(space_state_event(vec![top, bottom], vec![
            Some(space),
            Some(space2),
        ]));
        reactor.add_test_app(1);
        let wid = WindowId::new(1, 1);
        // 650..1050 across the seam at y=900, centre still on the top display.
        let straddling = CGRect::new(CGPoint::new(300., 650.), CGSize::new(600., 400.));
        reactor.add_test_window(wid, WindowServerId::new(101), Some(space), straddling);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.layout_manager.layout_engine.mark_window_floating(wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        reactor
            .layout_manager
            .layout_engine
            .store_floating_position(workspace, wid, straddling);
        reactor.ensure_active_drag(wid, &straddling);

        let pointer = CGPoint::new(500., 750.);
        crate::sys::window_server::set_cursor_location_override(Some(pointer));
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));
        crate::sys::window_server::set_cursor_location_override(None);

        // macOS may allow the overhang (a server drag rests clipped at the
        // seam), so the drop is watched, not corrected: no write, the
        // stored position is the drop itself, and only a later relocation
        // triggers the deterministic placement.
        let wsid = reactor.test_window_server_id(wid);
        assert_eq!(
            reactor.transaction_manager.get_target_frame(wsid),
            None,
            "a straddling drop is left where the user put it"
        );
        let finish = reactor.drag_manager.pointer_drags.seam_finish.expect("the drop is watched");
        assert_eq!(finish.window, wid);
        assert!(
            finish.fitted.is_none(),
            "no correction until a relocation is seen"
        );
        assert_eq!(
            reactor.layout_manager.layout_engine.get_floating_position(workspace, wid),
            Some(straddling),
            "the stored position follows the drop"
        );
        // The correction, when needed, lands fully on the pointer's display.
        assert_eq!(
            crate::actor::reactor::drops::seam_fitted(&[top, bottom], Some(pointer), straddling),
            Some(CGRect::new(CGPoint::new(300., 500.), straddling.size)),
        );
    }
}

mod float_frames_are_never_invented {
    use test_log::test;

    use super::*;

    fn reactor_with_float(frame: CGRect) -> (Reactor, WindowId, WindowServerId, SpaceId, CGRect) {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let wid = WindowId::new(1, 1);
        let wsid = WindowServerId::new(101);
        reactor.add_test_window(wid, wsid, Some(space), frame);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
        reactor.layout_manager.layout_engine.mark_window_floating(wid);
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        (reactor, wid, wsid, space, screen)
    }

    fn laid_out(
        reactor: &mut Reactor,
        space: SpaceId,
        screen: CGRect,
        wid: WindowId,
    ) -> Option<CGRect> {
        let gaps = reactor.config.settings.layout.gaps.clone();
        reactor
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
            .map(|(_, f)| f)
    }

    /// Preview's Open panel: a float whose only known frame is empty (the
    /// window server has not laid it out yet) gets no frame from rift at
    /// all — it used to be centred at 0x0.
    #[test]
    fn a_float_with_no_usable_frame_is_left_alone() {
        let empty = CGRect::new(CGPoint::new(0., 0.), CGSize::new(0., 0.));
        let (mut reactor, wid, _wsid, space, screen) = reactor_with_float(empty);
        assert_eq!(laid_out(&mut reactor, space, screen, wid), None);
    }

    /// An empty frame from the window server is the absence of a frame.
    #[test]
    fn an_empty_window_server_frame_is_not_adopted() {
        let at = CGRect::new(CGPoint::new(100., 100.), CGSize::new(300., 200.));
        let (mut reactor, wid, wsid, _space, _screen) = reactor_with_float(at);
        crate::sys::window_server::set_live_frame_override(
            wsid,
            Some(CGRect::new(CGPoint::new(0., 0.), CGSize::new(0., 0.))),
        );
        reactor.refresh_floating_frames_from_window_server();
        assert!(reactor.state.windows.window(wid).unwrap().frame_monotonic.same_as(at));

        let moved = CGRect::new(CGPoint::new(400., 300.), CGSize::new(300., 200.));
        crate::sys::window_server::set_live_frame_override(wsid, Some(moved));
        reactor.refresh_floating_frames_from_window_server();
        assert!(reactor.state.windows.window(wid).unwrap().frame_monotonic.same_as(moved));
        crate::sys::window_server::set_live_frame_override(wsid, None);
    }

    /// The user tiled it; leaving a workspace does not hand it back to a
    /// floating rule.
    #[test]
    fn a_users_tile_choice_survives_removal_from_a_workspace() {
        let at = CGRect::new(CGPoint::new(100., 100.), CGSize::new(300., 200.));
        let (mut reactor, wid, _wsid, space, _screen) = reactor_with_float(at);
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, wid));
        reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(wid));
        assert_eq!(reactor.state.windows.user_floating(wid), Some(false));

        reactor.handle_test_layout_event(LayoutEvent::WindowRemoved(wid));
        assert_eq!(
            reactor.state.windows.user_floating(wid),
            Some(false),
            "the user's choice is about the window, not the workspace"
        );
    }
}

mod display_archive;

/// Preview closes a window and leaves its window-server window behind,
/// ordered out but still listed on its desktop, for up to a minute. rift keeps
/// any window the window server still knows, so the closed window's tile stood
/// empty beside its neighbour until the id finally went.
mod closed_but_left_behind {
    use test_log::test;

    use super::*;
    use crate::sys::window_server::{
        set_window_ordered_in_override, set_window_spaces_override, set_window_suitability_override,
    };

    const APP: pid_t = 93;

    fn two_tiled() -> (Apps, Reactor, CGRect, SpaceId, WindowId, WindowServerId) {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, APP, make_windows(2));
        let closed = WindowId::new(APP, 2);
        let wsid = reactor.test_window_server_id(closed);
        assert_eq!(test_layout(&mut reactor, space, screen).len(), 2);
        set_window_spaces_override(wsid, Some(vec![space.get()]));
        set_window_suitability_override(wsid, Some(true));
        (apps, reactor, screen, space, closed, wsid)
    }

    fn clear(wsid: WindowServerId) {
        set_window_ordered_in_override(wsid, None);
        set_window_spaces_override(wsid, None);
        set_window_suitability_override(wsid, None);
    }

    /// Retargeted onto participation (decision 14). Upstream sets a window
    /// aside the moment its AX element is destroyed, so the tile is given
    /// back while the close animation still draws it -- sooner than the
    /// fork's wait for the order-out. The window is kept, set aside, until
    /// the window server lets it go: an AppKit window ordered out with
    /// `orderOut:` is reported the same way, and comes back (WL-08).
    #[test]
    fn a_destroyed_window_ordered_out_leaves_the_layout_at_once() {
        let (mut apps, mut reactor, screen, space, closed, wsid) = two_tiled();

        // The close animation: destroyed, still drawn for a moment, and gone
        // from the app's own list of windows.
        apps.windows.remove(&closed);
        set_window_ordered_in_override(wsid, Some(true));
        reactor.handle_event(Event::WindowInvalidated(
            closed,
            super::super::WindowInvalidationSource::AxDestroyedNotification,
        ));
        apps.simulate_until_quiet(&mut reactor);
        assert!(!has_window_in_layout(&mut reactor, space, screen, closed));

        set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowServerHidden(wsid));
        apps.simulate_until_quiet(&mut reactor);

        let layout = test_layout(&mut reactor, space, screen);
        assert_eq!(
            layout.len(),
            1,
            "the closed window's tile is given back: {layout:?}"
        );
        assert!(reactor.state.windows.is_temporarily_unavailable(closed));

        reactor.handle_event(Event::WindowClosed(wsid));
        clear(wsid);
        assert!(!reactor.state.windows.contains_window(closed));
        assert_eq!(test_layout(&mut reactor, space, screen).len(), 1);
    }

    #[test]
    fn a_window_destroyed_after_it_was_ordered_out_leaves_too() {
        let (mut apps, mut reactor, screen, space, closed, wsid) = two_tiled();

        set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowInvalidated(
            closed,
            super::super::WindowInvalidationSource::AxDestroyedNotification,
        ));
        apps.simulate_until_quiet(&mut reactor);

        assert_eq!(test_layout(&mut reactor, space, screen).len(), 1);
        assert!(reactor.state.windows.is_temporarily_unavailable(closed));
        reactor.handle_event(Event::WindowClosed(wsid));
        clear(wsid);
        assert!(!reactor.state.windows.contains_window(closed));
    }

    /// An AppKit window hidden with `orderOut:` and shown again: AppKit posts
    /// `AXUIElementDestroyed` on the hide and lists the window under a new
    /// element on the show, which on `main` read as Preview's close and
    /// brought the window back as a stranger, floating under the catch-all
    /// rule. Hidden is not closed: it comes back to its own slot (WL-08).
    #[test]
    fn a_window_hidden_by_its_app_comes_back_to_its_slot() {
        let (mut apps, mut reactor) = test_context();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, APP, make_windows(3));
        let hidden = WindowId::new(APP, 1);
        let wsid = reactor.test_window_server_id(hidden);
        set_window_suitability_override(wsid, Some(true));
        let before = test_layout(&mut reactor, space, screen);
        let info = reactor.state.windows.window(hidden).unwrap().info.clone();

        apps.windows.remove(&hidden);
        set_window_ordered_in_override(wsid, Some(false));
        reactor.handle_event(Event::WindowInvalidated(
            hidden,
            super::super::WindowInvalidationSource::AxDestroyedNotification,
        ));
        reactor.handle_event(Event::WindowServerHidden(wsid));
        apps.simulate_until_quiet(&mut reactor);
        assert_eq!(test_layout(&mut reactor, space, screen).len(), 2);
        assert!(
            reactor.state.windows.contains_window(hidden),
            "hidden, not closed"
        );

        set_window_ordered_in_override(wsid, Some(true));
        reactor.handle_event(Event::WindowServerUnhidden(wsid));
        reactor.handle_event(Event::WindowCreated(hidden, info, None, Some(MouseState::Up)));
        apps.simulate_until_quiet(&mut reactor);
        clear(wsid);

        assert_eq!(test_layout(&mut reactor, space, screen), before);
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(hidden));
    }

    /// An element replaced rather than destroyed -- the reason invalidation
    /// alone never retires a window -- keeps the window's slot while it
    /// stays drawn, and the app listing it again under a fresh element puts
    /// it back there. Retargeted: the fork left the tile up meanwhile, and
    /// upstream sets the window aside until the element returns.
    #[test]
    fn a_destroyed_element_on_a_window_still_drawn_is_kept() {
        let (mut apps, mut reactor, screen, space, closed, wsid) = two_tiled();
        let before = test_layout(&mut reactor, space, screen);

        set_window_ordered_in_override(wsid, Some(true));
        reactor.handle_event(Event::WindowInvalidated(
            closed,
            super::super::WindowInvalidationSource::AxDestroyedNotification,
        ));
        apps.simulate_until_quiet(&mut reactor);
        assert!(
            reactor
                .layout_manager
                .layout_engine
                .windows_on_space_in_layout_order(space)
                .contains(&closed),
            "the slot is kept"
        );

        let info = reactor.state.windows.window(closed).unwrap().info.clone();
        reactor.discover_test_windows(APP, vec![(closed, info)], vec![WindowId::new(APP, 1)]);
        clear(wsid);

        assert!(has_window_in_layout(&mut reactor, space, screen, closed));
        assert_eq!(test_layout(&mut reactor, space, screen), before);
    }
}

mod child_window_focus {
    use test_log::test;

    use super::*;

    /// Focus reported on an app's non-admitted child window (Lightroom's
    /// filmstrip) counts as focus on the real window, so commands aimed at
    /// the focused window — tiling it with the toggle — work.
    #[test]
    fn focus_on_a_child_window_targets_the_real_window_for_commands() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let main = WindowId::new(1, 1);
        let child = WindowId::new(1, 2);
        let main_frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.));
        let child_frame = CGRect::new(CGPoint::new(100., 650.), CGSize::new(1200., 150.));
        reactor.add_test_window(main, WindowServerId::new(101), Some(space), main_frame);
        reactor.add_test_window_with_manageability(
            child,
            WindowServerId::new(102),
            Some(space),
            child_frame,
            false,
        );
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, main, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, main));
        // Floating, like everything under a float-by-default catch-all.
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, main));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::ToggleWindowFloating,
        );
        assert!(!has_window_in_layout(&mut reactor, space, screen, main));
        // The layout's focus is on another of the app's windows, as after
        // working in it: only the child's report can move it to `main`.
        let other = WindowId::new(1, 3);
        let other_frame = CGRect::new(CGPoint::new(1300., 100.), CGSize::new(100., 100.));
        reactor.add_test_window(other, WindowServerId::new(103), Some(space), other_frame);
        assert!(reactor.assign_test_window_to_workspace(space, other, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, other));
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, other));
        assert_eq!(
            reactor.layout_manager.layout_engine.focused_window(),
            Some(other)
        );

        // Focus from the Dock: the window server reports the child.
        reactor.handle_event(Event::WindowServerFocusChanged(child, space));
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));

        // The toggle acts on the real window: it tiles.
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::ToggleWindowFloating,
        );
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
        assert!(!has_window_in_layout(&mut reactor, space, screen, child));
    }

    /// One app's documents stacked on one frame (Excel, in a stack): a child
    /// panel sits inside all of them, so the frames cannot say whose it is.
    /// Focus in one workbook's Find panel was credited to whichever sibling
    /// iterated first, and returning to the display raised that one. The
    /// window server names the parent, and that is the answer.
    #[test]
    fn focus_on_a_child_of_stacked_siblings_goes_to_its_real_parent() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let workspace = reactor.test_workspace(space, 0);
        let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.));
        let siblings: Vec<(WindowId, WindowServerId)> =
            (1..=4).map(|i| (WindowId::new(1, i), WindowServerId::new(100 + i))).collect();
        for &(wid, wsid) in &siblings {
            reactor.add_test_window(wid, wsid, Some(space), frame);
            assert!(reactor.assign_test_window_to_workspace(space, wid, workspace));
            reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, wid));
        }
        let find = WindowId::new(1, 9);
        let find_wsid = WindowServerId::new(109);
        let find_frame = CGRect::new(CGPoint::new(900., 200.), CGSize::new(375., 80.));
        reactor.add_test_window_with_manageability(find, find_wsid, Some(space), find_frame, false);

        for &(parent, parent_wsid) in &siblings {
            crate::sys::window_server::set_window_parent_override(find_wsid, Some(parent_wsid));
            reactor.handle_event(Event::WindowServerFocusChanged(find, space));
            assert_eq!(
                reactor.layout_manager.layout_engine.focused_window(),
                Some(parent)
            );
        }
        crate::sys::window_server::set_window_parent_override(find_wsid, None);
    }

    /// Cra keeps key focus on a bar attached to its browser window, a child
    /// it never lists through AX, so rift has never seen it. The window
    /// server still names the browser window as its parent, and that makes
    /// the bar's focus the browser window's: the tile key tiles it. It used
    /// to pass through unmapped and the command did nothing.
    #[test]
    fn focus_on_an_untracked_child_goes_to_its_server_parent() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let main = WindowId::new(1, 1);
        let main_wsid = WindowServerId::new(101);
        reactor.add_test_window(
            main,
            main_wsid,
            Some(space),
            CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.)),
        );
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, main, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, main));
        // Floating, like everything under a float-by-default catch-all.
        reactor.handle_test_layout_event(LayoutEvent::WindowFocused(space, main));
        let _ = reactor.layout_manager.layout_engine.handle_command(
            &mut reactor.state.windows,
            Some(space),
            &[space],
            &crate::common::collections::HashMap::default(),
            LayoutCommand::ToggleWindowFloating,
        );
        assert!(!has_window_in_layout(&mut reactor, space, screen, main));

        // Never added: focus names the bar by its server id alone.
        let bar_wsid = WindowServerId::new(109);
        let bar = WindowId::new(1, bar_wsid.as_u32());
        crate::sys::window_server::set_window_parent_override(bar_wsid, Some(main_wsid));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::WindowServerFocusChanged(bar, space));
        assert_eq!(reactor.main_window(), Some(main));
        assert_eq!(reactor.layout_manager.layout_engine.focused_window(), Some(main));

        reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        crate::sys::window_server::set_window_parent_override(bar_wsid, None);

        assert!(!reactor.layout_manager.layout_engine.is_window_floating(main));
        assert!(has_window_in_layout(&mut reactor, space, screen, main));
    }
}

mod admission {
    use test_log::test;

    use super::*;

    /// Focus on a window rift has never seen (its creation was missed) must
    /// not be rewritten onto an admitted sibling: sa+T on a fresh Preview
    /// document toggled the *previous* document, because the unknown window
    /// was "rooted" to it and the discovery that would have admitted the
    /// real window was skipped (preview-toggle.trace).
    #[test]
    fn focus_on_an_untracked_window_never_remaps_to_a_sibling() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let sibling = WindowId::new(1, 1);
        let frame = CGRect::new(CGPoint::new(100., 100.), CGSize::new(1200., 700.));
        reactor.add_test_window(sibling, WindowServerId::new(101), Some(space), frame);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, sibling, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, sibling));
        reactor.handle_event(Event::ApplicationGloballyActivated(1));
        reactor.handle_event(Event::ApplicationActivated(1, Quiet::No));

        // The window server resolves focus to a window rift never tracked.
        let unknown = WindowId::new(1, 999);
        reactor.handle_event(Event::WindowServerFocusChanged(unknown, space));
        assert_eq!(
            reactor.main_window(),
            Some(unknown),
            "focus stays on the unknown window, not an admitted sibling"
        );

        // A focused-window command is a no-op, never a toggle of the sibling.
        reactor.handle_test_layout_command(LayoutCommand::ToggleWindowFloating);
        assert!(
            !reactor.layout_manager.layout_engine.is_window_floating(sibling),
            "the admitted sibling must not be toggled in the unknown window's stead"
        );
    }

    /// A non-standard AX window (an app's panel) dragged with the mouse
    /// must not end up in a layout when the drag ends.
    #[test]
    fn a_drag_of_an_unmanageable_window_does_not_add_it_to_the_layout() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app(1);
        let panel = WindowId::new(1, 1);
        let frame = CGRect::new(CGPoint::new(300., 800.), CGSize::new(2000., 150.));
        reactor.add_test_window_with_manageability(
            panel,
            WindowServerId::new(101),
            Some(space),
            frame,
            false,
        );

        // The app reports the drag on the panel element.
        let moved = CGRect::new(CGPoint::new(320., 780.), CGSize::new(2000., 150.));
        reactor.handle_event(Event::WindowFrameChanged(
            panel,
            moved,
            None,
            Requested(false),
            Some(MouseState::Down),
        ));
        reactor.handle_event(Event::MouseUp(crate::actor::drag::MouseButton::Left));

        assert!(!has_window_in_layout(&mut reactor, space, screen, panel));
        assert!(!reactor.test_active_workspace_windows(space).contains(&panel));
        assert!(!reactor.layout_manager.layout_engine.is_window_floating(panel));

        // Nor by a plain WindowAdded from any other path.
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, panel));
        assert!(!has_window_in_layout(&mut reactor, space, screen, panel));
    }

    /// A JetBrains IDE re-reports its document window as `AXDialog` for as
    /// long as one of its own modals is up. Believing that took the IDE out
    /// of its tree at every Cmd+Shift+K (Push Commits) and reflowed whatever
    /// was tiled beside it — the window next door jumped to full width and
    /// back seconds later (jetbrains-modal.trace).
    #[test]
    fn a_modal_does_not_retire_the_window_it_covers() {
        let mut reactor = test_reactor();
        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.));
        let space = SpaceId::new(1);
        reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
        reactor.add_test_app_with_info(1, "com.jetbrains.PhpStorm", "PhpStorm");
        reactor.add_test_app_with_info(2, "com.anthropic.claudefordesktop", "Claude");

        let ide = WindowId::new(1, 1);
        let neighbour = WindowId::new(2, 1);
        let frame = CGRect::new(CGPoint::new(0., 0.), CGSize::new(720., 900.));
        reactor.add_test_window(ide, WindowServerId::new(101), Some(space), frame);
        reactor.add_test_window(neighbour, WindowServerId::new(102), Some(space), frame);
        let workspace = reactor.test_workspace(space, 0);
        assert!(reactor.assign_test_window_to_workspace(space, ide, workspace));
        assert!(reactor.assign_test_window_to_workspace(space, neighbour, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, ide));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(space, neighbour));
        {
            let window = reactor.state.windows.window_mut(ide).unwrap();
            window.info.bundle_id = Some("com.jetbrains.PhpStorm".into());
            window.info.ax_role = Some("AXWindow".into());
            window.info.ax_subrole = Some("AXStandardWindow".into());
        }
        let before = test_layout(&mut reactor, space, screen);

        // The modal opens: the IDE's own window comes back described as a
        // dialog, with the bundle id `WindowInfo` drops for a window it
        // thinks is not standard.
        let mut shadowed =
            make_window_info(frame, Some(WindowServerId::new(101)), "Convoy – Local", None);
        shadowed.is_standard = false;
        shadowed.ax_role = Some("AXWindow".into());
        shadowed.ax_subrole = Some("AXDialog".into());
        let modal = WindowId::new(1, 2);
        let modal_frame = CGRect::new(CGPoint::new(320., 180.), CGSize::new(800., 530.));
        let modal_info = make_window_info(
            modal_frame,
            Some(WindowServerId::new(103)),
            "Push Commits to panel",
            Some("com.jetbrains.PhpStorm"),
        );
        reactor
            .discover_test_windows(1, vec![(modal, modal_info), (ide, shadowed)], vec![modal, ide]);

        assert!(
            has_window_in_layout(&mut reactor, space, screen, ide),
            "the window under the modal must keep its place in the tree"
        );
        assert_eq!(
            test_layout(&mut reactor, space, screen),
            before,
            "nothing tiled beside it may move"
        );
        let window = reactor.state.windows.window(ide).unwrap();
        assert!(window.is_manageable);
        assert_eq!(
            window.info.bundle_id.as_deref(),
            Some("com.jetbrains.PhpStorm"),
            "the report's blanked identity must not be copied over"
        );
        assert_eq!(window.info.ax_subrole.as_deref(), Some("AXStandardWindow"));
    }
}

/// Premiere, 2026-12-03: the only window on its desktop, and one rift did not
/// manage (its manage rule had stopped matching). macOS focused it on the
/// switch, and rift's empty-desktop focus handed that focus to Finder. A
/// window the window server has focused there that rift does not manage
/// means the desktop is in use, whatever rift's own workspace says.
#[test]
fn arriving_where_an_unmanaged_window_has_focus_leaves_focus_alone() {
    use crate::sys::window_server::{focus_desktop_calls, set_key_focused_window_override};
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let home = SpaceId::new(1);
    let premiere_desktop = SpaceId::new(2);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(home)]));
    set_key_focused_window_override(premiere_desktop, Some(WindowId::new(9, 900)));
    let before = focus_desktop_calls();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(premiere_desktop)]));

    set_key_focused_window_override(premiere_desktop, None);
    assert_eq!(
        focus_desktop_calls(),
        before,
        "rift focused the desktop over Premiere"
    );
}

/// The case the empty-desktop focus exists for: nothing has focus on the
/// desktop arrived on, so the app still active is one whose windows are all
/// elsewhere, and typing would go to a window nobody can see.
#[test]
fn arriving_on_an_empty_desktop_still_focuses_the_desktop() {
    use crate::sys::window_server::focus_desktop_calls;
    let mut reactor = test_reactor();
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(1))]));
    let before = focus_desktop_calls();

    reactor.handle_event(space_state_event(vec![screen], vec![Some(SpaceId::new(2))]));

    assert!(
        focus_desktop_calls() > before,
        "an empty desktop should take focus"
    );
}

/// A window of another virtual workspace is parked off screen but still on
/// the same macOS desktop, so it can still be the window server's key window
/// there after switching to an empty workspace. It is rift's, and hidden:
/// the desktop is empty and takes focus, as before.
#[test]
fn a_parked_window_of_another_workspace_does_not_keep_focus_off_the_desktop() {
    use crate::sys::window_server::{focus_desktop_calls, set_key_focused_window_override};
    let (mut apps, mut reactor) = test_context_with_workspace_count(2);
    let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1000., 1000.));
    let space = SpaceId::new(1);
    reactor.handle_event(space_state_event(vec![screen], vec![Some(space)]));
    reactor.handle_events(apps.make_app(1, make_windows(1)));
    apps.simulate_until_quiet(&mut reactor);
    let window = WindowId::new(1, 1);
    let first = reactor.test_workspace(space, 0);
    let second = reactor.test_workspace(space, 1);
    assert_eq!(reactor.test_workspace_for_window(space, window), Some(first));
    assert!(reactor.set_test_active_workspace(space, second));
    assert!(reactor.test_active_workspace_windows(space).is_empty());
    set_key_focused_window_override(space, Some(window));
    let before = focus_desktop_calls();

    reactor.focus_desktop_if_active_workspace_empty(space);

    set_key_focused_window_override(space, None);
    assert_eq!(focus_desktop_calls(), before + 1);
}
