use objc2_core_foundation::{CGPoint, CGRect, CGSize};

use super::*;
use crate::actor::reactor::Reactor;

fn screen(id: u32, display: &str, space: u64) -> ScreenInfo {
    ScreenInfo {
        id: crate::sys::screen::ScreenId::new(id),
        display_uuid: display.into(),
        name: None,
        frame: CGRect::new(
            CGPoint::new((id - 1) as f64 * 1000.0, 0.0),
            CGSize::new(1000.0, 800.0),
        ),
        is_builtin: false,
        backing_scale: 1.0,
        space: Some(SpaceId::new(space)),
    }
}

fn sample(screens: Vec<ScreenInfo>) -> NativeSnapshot {
    let inventory = screens
        .iter()
        .map(|s| (s.display_uuid.clone(), s.space.into_iter().collect()))
        .collect();
    NativeSnapshot {
        screens,
        inventory,
        converter: CoordinateConverter::from_height(800.0),
        names: HashMap::default(),
        quiet: true,
    }
}

/// Fake native query data, with automatic cleanup; all acceptance, quarantine,
/// settling, retry and deduplication decisions remain in the production actor.
struct Rig {
    actor: SpacesActor,
    snapshots: actor::Receiver<wm_controller::WmEvent>,
    events: actor::Receiver<reactor::Event>,
    spaces: HashSet<SpaceId>,
    windows: HashSet<WindowServerId>,
}

impl Rig {
    fn new() -> Self {
        let (wm, snapshots) = actor::channel();
        let (reactor, events) = actor::channel();
        let (actor, _) = SpacesActor::new_for_tests(reactor, wm);
        Self {
            actor,
            snapshots,
            events,
            spaces: HashSet::default(),
            windows: HashSet::default(),
        }
    }

    fn membership(&mut self, space: u64, ids: &[u32]) {
        let space = SpaceId::new(space);
        self.spaces.insert(space);
        window_server::set_space_window_list_for_space_override(space.get(), Some(ids.to_vec()));
    }

    fn native_home(&mut self, window: u32, space: Option<u64>) {
        let id = WindowServerId::new(window);
        self.windows.insert(id);
        window_server::set_window_spaces_override(id, space.map(|s| vec![s]));
    }

    fn tick(
        &mut self,
        attempt: u8,
        snapshot: Option<NativeSnapshot>,
    ) -> Option<ForwardedSpaceState> {
        if let Some(snapshot) = &snapshot {
            for space in snapshot.inventory.values().flatten() {
                if self.spaces.insert(*space) {
                    window_server::set_space_window_list_for_space_override(
                        space.get(),
                        Some(vec![]),
                    );
                }
            }
        }
        self.actor.process_screen_refresh(attempt, snapshot);
        let result = self.snapshots.try_recv().ok().map(|(_, event)| match event {
            wm_controller::WmEvent::SpaceStateUpdated(state, converter) => {
                assert_eq!(
                    converter.convert_point(CGPoint::ZERO),
                    Some(CGPoint::new(0.0, 800.0))
                );
                for screen in &state.screens {
                    if let Some(space) = screen.space {
                        assert!(
                            state
                                .display_space_ids
                                .get(&screen.display_uuid)
                                .is_some_and(|spaces| spaces.contains(&space)),
                            "forwarded current Space must belong to its display: {state:?}"
                        );
                    }
                }
                state
            }
            other => panic!("unexpected controller event: {other:?}"),
        });
        assert!(
            self.snapshots.try_recv().is_err(),
            "one native sample must produce at most one commit"
        );
        result
    }

    fn event(&mut self, event: Event) { self.actor.handle_event(event); }

    fn notifications(&mut self) -> Vec<reactor::Event> {
        std::iter::from_fn(|| self.events.try_recv().ok().map(|(_, event)| event)).collect()
    }
}

impl Drop for Rig {
    fn drop(&mut self) {
        for space in &self.spaces {
            window_server::set_space_window_list_for_space_override(space.get(), None);
            window_server::set_space_membership_query_failed((*space).into(), false);
        }
        for window in &self.windows {
            window_server::set_window_spaces_override(*window, None);
        }
    }
}

#[test]
fn active_display_resolution_prefers_uuid_then_active_space_then_screen_order() {
    let screens = vec![screen(1, "left", 1), screen(2, "right", 2)];
    for (uuid, active, expected) in [
        (Some("right"), Some(1), 2),
        (Some("missing"), Some(2), 2),
        (None, Some(2), 2),
        (Some("missing"), None, 1),
        (None, Some(99), 1),
    ] {
        assert_eq!(
            SpacesActor::resolve_active_display_space(&screens, uuid, active.map(SpaceId::new)),
            Some(SpaceId::new(expected))
        );
    }
}

#[test]
fn active_display_change_updates_command_context_once_without_a_layout_refresh() {
    let mut rig = Rig::new();
    rig.tick(
        0,
        Some(sample(vec![screen(1, "left", 1), screen(2, "right", 2)])),
    )
    .unwrap();
    rig.actor.handle_active_display_changed_for(Some("right"));
    assert!(
        matches!(rig.notifications().as_slice(), [reactor::Event::ActiveDisplayChanged {
        menu_bar_space: Some(space), command_space: Some(command),
    }] if *space == SpaceId::new(2) && space == command)
    );
    rig.actor.handle_active_display_changed_for(Some("right"));
    assert!(rig.notifications().is_empty());
    assert!(rig.snapshots.try_recv().is_err());
}

#[test]
fn every_physical_reconfiguration_revokes_authority_but_begin_only_does_not() {
    use DisplayReconfigFlags as F;
    for (flags, revokes) in [
        (F::empty(), false),
        (F::BEGIN_CONFIGURATION, false),
        (F::ADD, true),
        (F::REMOVE, true),
        (F::MOVED, true),
        (F::SET_MAIN, true),
        (F::SET_MODE, true),
        (F::ENABLED, true),
        (F::DISABLED, true),
        (F::MIRROR, true),
        (F::UNMIRROR, true),
        (F::DESKTOP_SHAPE_CHANGED, true),
        (
            F::BEGIN_CONFIGURATION | F::SET_MAIN | F::DESKTOP_SHAPE_CHANGED,
            true,
        ),
    ] {
        let mut rig = Rig::new();
        let before = rig.tick(0, Some(sample(vec![screen(1, "laptop", 1)]))).unwrap();
        rig.event(Event::DisplayReconfigured { display_id: 1, flags });
        assert_eq!(
            rig.actor.topology_guard().invalidated_revision() > before.revision,
            revokes,
            "{flags:?}"
        );
        assert_eq!(rig.notifications().len(), usize::from(revokes), "{flags:?}");
        assert!(rig.snapshots.try_recv().is_err());
    }
}

#[test]
fn sleep_lock_and_overlapping_holds_require_a_fresh_settled_sample_after_every_release() {
    for (holds, releases) in [
        (vec![Event::SystemWillSleep], vec![Event::SystemDidWake]),
        (vec![Event::SessionDidResignActive], vec![
            Event::SessionDidBecomeActive,
        ]),
        (
            vec![Event::SystemWillSleep, Event::SessionDidResignActive],
            vec![Event::SystemDidWake, Event::SessionDidBecomeActive],
        ),
        (
            vec![Event::SessionDidResignActive, Event::SystemWillSleep],
            vec![Event::SessionDidBecomeActive, Event::SystemDidWake],
        ),
    ] {
        let mut rig = Rig::new();
        rig.membership(1, &[7]);
        let before = rig.tick(0, Some(sample(vec![screen(1, "laptop", 1)]))).unwrap();
        let history = rig.actor.state.last_user_space_by_display.clone();
        for hold in holds {
            rig.event(hold);
        }
        rig.notifications();
        rig.event(Event::WindowServerAppeared(
            WindowServerId::new(8),
            SpaceId::new(99),
        ));
        rig.event(Event::WindowServerDestroyed(
            WindowServerId::new(7),
            SpaceId::new(1),
        ));
        rig.event(Event::SpaceCreated(SpaceId::new(99)));
        rig.event(Event::SpaceDestroyed(SpaceId::new(1)));
        // Even an apparently coherent login/display report cannot release a lifecycle hold.
        for _ in 0..2 {
            assert!(
                rig.tick(REFRESH_MAX_RETRIES, Some(sample(vec![screen(1, "login", 99)])))
                    .is_none()
            );
        }
        assert!(rig.notifications().is_empty());
        assert_eq!(rig.actor.state.screens, before.screens);
        assert_eq!(
            rig.actor.state.visible_window_spaces,
            before.active_window_spaces
        );
        for (index, release) in releases.iter().enumerate() {
            rig.event(release.clone());
            if index + 1 < releases.len() {
                assert!(rig.tick(0, Some(sample(before.screens.clone()))).is_none());
            }
        }
        let fresh = sample(before.screens.clone());
        assert!(rig.tick(0, Some(fresh.clone())).is_none());
        let after = rig.tick(1, Some(fresh)).unwrap();
        assert!(after.authoritative && after.membership_complete);
        assert_eq!(after.active_window_spaces, before.active_window_spaces);
        assert_eq!(rig.actor.state.last_user_space_by_display, history);
    }
}

#[test]
fn duplicate_session_notifications_do_not_repeat_revocation_or_resume() {
    let mut rig = Rig::new();
    rig.event(Event::SessionDidBecomeActive);
    assert!(rig.notifications().is_empty());
    // The lock revokes authority and tells the reactor's relaunch clock; the
    // unlock resumes.
    for (event, sent) in [
        (Event::SessionDidResignActive, 2),
        (Event::SessionDidBecomeActive, 1),
    ] {
        rig.event(event.clone());
        assert_eq!(rig.notifications().len(), sent);
        rig.event(event);
        assert!(rig.notifications().is_empty());
    }
}

/// The reactor's relaunch clock leaves out time the Mac was asleep or
/// locked, so it hears both edges of each (WL-15).
#[test]
fn sleep_and_lock_reach_the_reactor_with_their_ends() {
    let mut rig = Rig::new();
    for (event, forwarded) in [
        (Event::SystemWillSleep, "SystemWillSleep"),
        (Event::SystemDidWake, "SystemWoke"),
        (Event::SessionDidResignActive, "SessionDidResignActive"),
        (Event::SessionDidBecomeActive, "SessionDidBecomeActive"),
    ] {
        rig.event(event);
        let sent: Vec<String> =
            rig.notifications().iter().map(|event| format!("{event:?}")).collect();
        assert!(
            sent.iter().any(|event| event == forwarded),
            "{forwarded}: {sent:?}"
        );
    }
}

#[test]
fn inconclusive_samples_never_erase_accepted_topology_or_history_and_can_recover() {
    let good = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    let mut invalid = vec![("unavailable", None), ("no displays", Some(sample(vec![])))];
    for kind in [
        "duplicate Space",
        "duplicate UUID",
        "missing UUID",
        "zero width",
        "negative height",
        "NaN origin",
        "infinite scale",
        "zero scale",
        "unresolved Space",
        "missing inventory",
        "wrong current Space",
        "shared inventory",
    ] {
        let mut bad = good.clone();
        match kind {
            "duplicate Space" => bad.screens[1].space = bad.screens[0].space,
            "duplicate UUID" => bad.screens[1].display_uuid = "left".into(),
            "missing UUID" => bad.screens[0].display_uuid.clear(),
            "zero width" => bad.screens[0].frame.size.width = 0.0,
            "negative height" => bad.screens[0].frame.size.height = -1.0,
            "NaN origin" => bad.screens[0].frame.origin.y = f64::NAN,
            "infinite scale" => bad.screens[0].backing_scale = f64::INFINITY,
            "zero scale" => bad.screens[0].backing_scale = 0.0,
            "unresolved Space" => bad.screens[0].space = None,
            "missing inventory" => {
                bad.inventory.remove("right");
            }
            "wrong current Space" => {
                bad.inventory.insert("left".into(), vec![SpaceId::new(99)]);
            }
            "shared inventory" => {
                bad.inventory.get_mut("right").unwrap().push(SpaceId::new(1));
            }
            _ => unreachable!(),
        }
        invalid.push((kind, Some(bad)));
    }
    for (case, invalid) in invalid {
        let mut rig = Rig::new();
        let before = rig.tick(0, Some(good.clone())).unwrap();
        let history = rig.actor.state.last_user_space_by_display.clone();
        assert!(rig.tick(0, invalid).is_none(), "{case}");
        assert_eq!(rig.actor.state.screens, before.screens, "{case}");
        assert_eq!(
            rig.actor.state.last_forwarded.as_ref().unwrap().revision,
            before.revision,
            "{case}"
        );
        let revoked = rig.actor.topology_guard().invalidated_revision();
        assert!(
            revoked > before.revision,
            "{case}: rejected native data revokes writes"
        );
        rig.notifications();
        rig.event(Event::WindowServerAppeared(
            WindowServerId::new(99),
            SpaceId::new(2),
        ));
        rig.event(Event::WindowServerDestroyed(
            WindowServerId::new(99),
            SpaceId::new(1),
        ));
        assert!(
            rig.notifications().is_empty(),
            "{case}: stale window events are quarantined"
        );
        assert!(rig.tick(1, Some(good.clone())).is_none(), "{case}");
        let recovered = rig.tick(2, Some(good.clone())).unwrap();
        assert_eq!(recovered.screens, before.screens, "{case}");
        assert_eq!(rig.actor.state.last_user_space_by_display, history, "{case}");
    }
}

#[test]
fn recovery_requires_consecutive_full_samples_and_a_quiet_window_server() {
    let mut base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    base.inventory.get_mut("left").unwrap().push(SpaceId::new(4));
    for change in [
        "origin",
        "size",
        "scale",
        "native ID",
        "inactive inventory",
        "enumeration",
        "inventory enumeration",
        "busy",
    ] {
        let mut rig = Rig::new();
        rig.tick(0, Some(base.clone())).unwrap();
        rig.event(Event::DisplayReconfigured {
            display_id: 1,
            flags: DisplayReconfigFlags::MOVED,
        });
        assert!(rig.tick(0, Some(base.clone())).is_none());
        let mut next = base.clone();
        match change {
            "origin" => next.screens[0].frame.origin.y = -800.0,
            "size" => next.screens[0].frame.size.width = 1200.0,
            "scale" => next.screens[0].backing_scale = 2.0,
            "native ID" => next.screens[0].id = crate::sys::screen::ScreenId::new(9),
            "inactive inventory" => next.inventory.get_mut("left").unwrap().push(SpaceId::new(3)),
            "enumeration" => next.screens.reverse(),
            "inventory enumeration" => next.inventory.get_mut("left").unwrap().reverse(),
            "busy" => next.quiet = false,
            _ => unreachable!(),
        }
        let observed = rig.tick(1, Some(next));
        if matches!(change, "enumeration" | "inventory enumeration") {
            assert!(observed.is_some());
            continue;
        }
        assert!(observed.is_none(), "{change}");
        let last = rig.tick(2, Some(base.clone()));
        if change == "busy" {
            assert!(last.is_some());
        } else {
            assert!(
                last.is_none(),
                "{change}: an older matching sample is not consecutive"
            );
            assert!(rig.tick(3, Some(base.clone())).is_some(), "{change}");
        }
    }
}

#[test]
fn retry_exhaustion_keeps_recovery_owed_and_stale_timers_cannot_release_it() {
    let mut rig = Rig::new();
    let good = sample(vec![screen(1, "laptop", 1)]);
    let before = rig.tick(0, Some(good.clone())).unwrap();
    // Membership can discover an unavailable native sample before the physical callback.
    // No callback is needed to retain retry debt or revoke stale write authority.
    for attempt in 0..=REFRESH_MAX_RETRIES + 1 {
        assert!(rig.tick(attempt, None).is_none());
        assert!(rig.actor.topology_guard().invalidated_revision() > before.revision);
        assert!(rig.actor.state.refresh_pending);
        assert_eq!(
            rig.actor.topology_guard().invalidated_revision(),
            before.revision + 1
        );
    }
    assert!(rig.tick(0, Some(good.clone())).is_none());
    rig.event(Event::ProcessScreenRefresh {
        revision: before.revision,
        attempt: 0,
    });
    assert!(rig.actor.state.refresh_pending);
    assert!(rig.snapshots.try_recv().is_err());
    assert!(rig.tick(1, Some(good)).is_some());
}

#[test]
fn topology_changes_report_only_the_spaces_that_need_resizing() {
    let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    for change in ["attach", "detach", "resize", "move", "main display"] {
        let mut rig = Rig::new();
        rig.tick(0, Some(base.clone())).unwrap();
        let mut next = base.clone();
        match change {
            "attach" => {
                let s = screen(3, "projector", 3);
                next.inventory.insert("projector".into(), vec![SpaceId::new(3)]);
                next.screens.push(s);
            }
            "detach" => {
                next.screens.pop();
                next.inventory.remove("right");
            }
            "resize" => next.screens[0].frame.size.width = 1200.0,
            "move" => next.screens[0].frame.origin.x = -1000.0,
            "main display" => {
                next.screens.reverse();
                rig.event(Event::DisplayReconfigured {
                    display_id: 2,
                    flags: DisplayReconfigFlags::SET_MAIN,
                });
            }
            _ => unreachable!(),
        }
        assert!(rig.tick(0, Some(next.clone())).is_none(), "{change}");
        let after = rig.tick(1, Some(next)).unwrap();
        assert_eq!(after.display_set_changed, matches!(change, "attach" | "detach"));
        assert!(after.should_force_refresh_layout);
        let expected = match change {
            "attach" => vec![(SpaceId::new(3), CGSize::new(1000.0, 800.0))],
            "resize" => vec![(SpaceId::new(1), CGSize::new(1200.0, 800.0))],
            _ => vec![],
        };
        assert_eq!(after.resized_spaces, expected, "{change}");
    }
}

#[test]
fn desktop_replacement_switch_and_migration_follow_full_inventory_identity() {
    let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    for case in [
        "new replacement",
        "ordinary switch",
        "known target",
        "old migrated hidden",
        "old migrated visible",
        "incomplete then replacement",
        "ambiguous replacement",
        "inactive replacement",
        "inactive replacement after disconnect",
    ] {
        let mut rig = Rig::new();
        let mut initial = base.clone();
        initial.inventory.get_mut("left").unwrap().push(SpaceId::new(3));
        let before = rig.tick(0, Some(initial)).unwrap();
        let mut next = base.clone();
        next.screens[0].space = Some(SpaceId::new(4));
        next.inventory.insert("left".into(), vec![SpaceId::new(3), SpaceId::new(4)]);
        match case {
            "ordinary switch" => {
                next.screens[0].space = Some(SpaceId::new(3));
                next.inventory.insert("left".into(), vec![SpaceId::new(1), SpaceId::new(3)]);
            }
            "known target" => {
                next.screens[0].space = Some(SpaceId::new(3));
                next.inventory.insert("left".into(), vec![SpaceId::new(3)]);
            }
            "old migrated hidden" => {
                next.inventory.insert("left".into(), vec![SpaceId::new(4)]);
                next.inventory.get_mut("right").unwrap().push(SpaceId::new(1));
            }
            "old migrated visible" => {
                next.inventory.insert("left".into(), vec![SpaceId::new(4)]);
                next.screens[1].space = Some(SpaceId::new(1));
                next.inventory.insert("right".into(), vec![SpaceId::new(1), SpaceId::new(2)]);
            }
            "ambiguous replacement" => {
                next.inventory.insert("left".into(), vec![SpaceId::new(4)]);
            }
            "inactive replacement" | "inactive replacement after disconnect" => {
                next.screens[0].space = Some(SpaceId::new(1));
                next.inventory.insert("left".into(), vec![SpaceId::new(1), SpaceId::new(4)]);
            }
            "incomplete then replacement" => {
                let mut invalid = next.clone();
                invalid.inventory.remove("left");
                assert!(rig.tick(0, Some(invalid)).is_none());
                assert_eq!(
                    rig.actor.state.last_user_space_by_display["left"],
                    SpaceId::new(1)
                );
            }
            _ => {}
        }
        if case == "inactive replacement after disconnect" {
            let detached = sample(vec![screen(2, "right", 2)]);
            assert!(rig.tick(0, Some(detached.clone())).is_none());
            rig.tick(1, Some(detached)).unwrap();
        }
        if case.starts_with("old migrated") {
            // Desktops change displays only with a physical reconfiguration.
            rig.event(Event::DisplayReconfigured {
                display_id: 1,
                flags: DisplayReconfigFlags::ADD,
            });
        }
        // Coalesce with a queued native query; the notification carries no remap hint.
        rig.event(Event::ScreenRefreshRequested);
        rig.event(Event::SpaceInventoryChanged);
        let first = rig.tick(0, Some(next.clone()));
        if case == "ambiguous replacement" {
            assert!(first.is_none());
            for attempt in 1..=REFRESH_MAX_RETRIES {
                assert!(rig.tick(attempt, Some(next.clone())).is_none());
            }
            assert_eq!(
                rig.actor.state.last_forwarded.as_ref().unwrap().revision,
                before.revision
            );
            assert_eq!(
                rig.actor.state.last_known_display_space_ids,
                before.display_space_ids
            );
            assert!(rig.tick(0, Some(base.clone())).is_none());
            assert!(rig.tick(1, Some(base.clone())).is_some());
            continue;
        }
        let after = if case == "ordinary switch" {
            first.unwrap()
        } else {
            assert!(first.is_none(), "{case}");
            rig.tick(1, Some(next)).unwrap()
        };
        let expected = if matches!(case, "new replacement" | "incomplete then replacement") {
            vec![(SpaceId::new(1), SpaceId::new(4))]
        } else if case.starts_with("inactive replacement") {
            vec![(SpaceId::new(3), SpaceId::new(4))]
        } else {
            vec![]
        };
        assert_eq!(after.space_remaps, expected, "{case}");
    }
}

#[test]
fn partial_return_does_not_steal_an_absent_displays_desktop_history() {
    let mut rig = Rig::new();
    rig.tick(
        0,
        Some(sample(vec![screen(1, "builtin", 1), screen(2, "external", 2)])),
    )
    .unwrap();
    let transient = sample(vec![screen(1, "external", 1)]);
    assert!(rig.tick(0, Some(transient.clone())).is_none());
    let displaced = rig.tick(1, Some(transient)).unwrap();
    assert!(displaced.space_remaps.is_empty());
    assert_eq!(
        rig.actor.state.last_user_space_by_display.get("external"),
        Some(&SpaceId::new(2))
    );
    let returned = sample(vec![screen(1, "builtin", 1), screen(2, "external", 4)]);
    assert!(rig.tick(0, Some(returned.clone())).is_none());
    assert_eq!(rig.tick(1, Some(returned)).unwrap().space_remaps, vec![(
        SpaceId::new(2),
        SpaceId::new(4)
    )]);
}

#[test]
fn fullscreen_changes_preserve_other_displays_user_context_in_any_enumeration_order() {
    let fullscreen = SpaceId::new(0x400000002);
    for (current_left, reversed, expected_left) in [(3, false, 3), (3, true, 3), (2, false, 1)] {
        let mut rig = Rig::new();
        let mut base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
        base.inventory.get_mut("left").unwrap().push(SpaceId::new(3));
        rig.tick(0, Some(base.clone())).unwrap();
        let mut next = sample(vec![
            screen(1, "left", current_left),
            screen(2, "right", fullscreen.get()),
        ]);
        // Model a coherent native inventory, independent from the temporary current-space callback.
        next.inventory = base.inventory.clone();
        next.inventory.get_mut("right").unwrap().push(fullscreen);
        if current_left == 2 {
            next.inventory.insert("left".into(), vec![SpaceId::new(2)]);
            next.inventory.insert("right".into(), vec![fullscreen]);
        }
        if reversed {
            next.screens.reverse();
        }
        if current_left == 2 {
            assert!(rig.tick(0, Some(next.clone())).is_none());
            assert!(rig.tick(1, Some(next)).is_none());
            assert_eq!(rig.actor.state.screens, base.screens);
            assert_eq!(rig.actor.state.last_known_display_space_ids, base.inventory);
            // A fresh inventory/current-space pair resolves the contamination.
            next = base.clone();
            next.screens[1].space = Some(fullscreen);
            next.inventory.get_mut("right").unwrap().push(fullscreen);
            if reversed {
                next.screens.reverse();
            }
        }
        let after = match rig.tick(0, Some(next.clone())) {
            Some(s) => s,
            None => rig.tick(1, Some(next)).unwrap(),
        };
        assert_eq!(
            after.screens.iter().find(|s| s.display_uuid == "left").unwrap().space,
            Some(SpaceId::new(expected_left))
        );
        assert_eq!(
            after.screens.iter().find(|s| s.display_uuid == "right").unwrap().space,
            None
        );
        assert!(after.fullscreen_spaces.contains(&fullscreen));
        assert!(!after.active_window_spaces.values().any(|s| *s == fullscreen));
    }
}

#[test]
fn borrowing_a_fullscreen_displays_desktop_needs_physical_evidence_or_persistence() {
    let fullscreen = SpaceId::new(0x400000002);
    for case in ["transient", "persistent", "set main"] {
        let mut rig = Rig::new();
        let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
        rig.tick(0, Some(base.clone())).unwrap();
        let mut entered = base.clone();
        entered.screens[1].space = Some(fullscreen);
        entered.inventory.get_mut("right").unwrap().push(fullscreen);
        let accepted = rig.tick(0, Some(entered.clone())).unwrap();
        // Later, while right is already fullscreen, left reports right's desktop.
        let mut borrowed = entered.clone();
        borrowed.screens[0].space = Some(SpaceId::new(2));
        borrowed.inventory.insert("left".into(), vec![SpaceId::new(1), SpaceId::new(2)]);
        borrowed.inventory.insert("right".into(), vec![fullscreen]);
        borrowed.screens.reverse();
        let (samples, hits) = match case {
            "transient" => (3, u8::MAX),
            "persistent" => (REFRESH_MAX_RETRIES, REFRESH_MAX_RETRIES),
            _ => {
                rig.event(Event::DisplayReconfigured {
                    display_id: 1,
                    flags: DisplayReconfigFlags::SET_MAIN,
                });
                (DISPLAY_STABLE_REQUIRED_HITS, DISPLAY_STABLE_REQUIRED_HITS)
            }
        };
        for attempt in 0..samples {
            let forwarded = rig.tick(attempt, Some(borrowed.clone()));
            if attempt + 1 < hits {
                assert!(forwarded.is_none(), "{case} {attempt}");
                let last = rig.actor.state.last_forwarded.as_ref().unwrap();
                assert_eq!(last.display_space_ids, accepted.display_space_ids, "{case}");
                assert_eq!(rig.actor.state.screens, accepted.screens, "{case}");
            } else {
                let moved = forwarded.expect(case);
                assert_eq!(moved.display_space_ids["left"], vec![
                    SpaceId::new(1),
                    SpaceId::new(2)
                ]);
            }
        }
        if case == "transient" {
            assert!(rig.tick(0, Some(entered.clone())).is_none());
            let settled = rig.tick(1, Some(entered)).unwrap();
            assert_eq!(settled.display_space_ids, accepted.display_space_ids);
            assert_eq!(settled.screens, accepted.screens);
        }
    }
    // A returning display reclaiming its own desktop later is not borrowing.
    let mut rig = Rig::new();
    let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    rig.tick(0, Some(base.clone())).unwrap();
    let mut departed = sample(vec![screen(1, "left", 1)]);
    departed.inventory.insert("left".into(), vec![SpaceId::new(1), SpaceId::new(2)]);
    let mut returned = sample(vec![screen(1, "left", 1), screen(2, "right", 4)]);
    returned.inventory = departed.inventory.clone();
    returned.inventory.insert("right".into(), vec![SpaceId::new(4)]);
    for stage in [departed, returned] {
        assert!(rig.tick(0, Some(stage.clone())).is_none());
        rig.tick(1, Some(stage)).unwrap();
    }
    let mut reclaimed = sample(vec![screen(1, "left", 1), screen(2, "right", 4)]);
    reclaimed
        .inventory
        .insert("right".into(), vec![SpaceId::new(2), SpaceId::new(4)]);
    assert!(rig.tick(0, Some(reclaimed)).is_some());
}

#[test]
fn fullscreen_space_lifecycle_is_neither_identity_loss_nor_display_churn() {
    let fullscreen = SpaceId::new(0x400000002);
    let mut rig = Rig::new();
    let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    rig.tick(0, Some(base.clone())).unwrap();
    rig.notifications();
    let mut entered = base.clone();
    entered.screens[1].space = Some(fullscreen);
    entered.inventory.get_mut("right").unwrap().push(fullscreen);
    let state = rig.tick(0, Some(entered)).unwrap();
    assert!(state.fullscreen_spaces.contains(&fullscreen));
    assert_eq!(state.display_space_ids["right"], vec![SpaceId::new(2)]);
    // Switching away keeps the fullscreen Space alive and still reported.
    let mut away = base.clone();
    away.inventory.get_mut("right").unwrap().push(fullscreen);
    let state = rig.tick(0, Some(away)).unwrap();
    assert!(
        state.fullscreen_spaces.contains(&fullscreen),
        "a hidden fullscreen Space exists"
    );
    // Exiting destroys it: that is an application lifecycle, not display churn.
    let state = rig.tick(0, Some(base)).unwrap();
    assert!(state.fullscreen_spaces.is_empty());
    assert!(!state.should_force_refresh_layout && !state.display_set_changed);
    assert!(state.space_remaps.is_empty());
    assert!(!rig.actor.state.display_churn_active);
    assert!(
        !rig.notifications()
            .iter()
            .any(|event| matches!(event, reactor::Event::TopologyInvalidated(_))),
        "fullscreen exit must not revoke frame authority like a display change"
    );
}

#[test]
fn duplicate_window_listings_use_previous_active_home_then_live_native_home() {
    for (previous, native, expected) in [
        (Some(1), None, 1),
        (Some(1), Some(2), 1),
        (Some(3), Some(2), 2),
        (None, Some(2), 2),
    ] {
        for reversed in [false, true] {
            let mut rig = Rig::new();
            let mut initial = sample(vec![
                screen(1, "left", previous.unwrap_or(1)),
                screen(2, "right", 2),
            ]);
            initial.inventory.insert("left".into(), vec![SpaceId::new(1), SpaceId::new(3)]);
            if let Some(previous) = previous {
                rig.membership(previous, &[7]);
            }
            rig.tick(0, Some(initial.clone())).unwrap();
            rig.membership(1, &[7]);
            rig.membership(2, &[7]);
            rig.native_home(7, native);
            let mut next = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
            next.inventory = initial.inventory;
            if reversed {
                next.screens.reverse();
            }
            let after = rig.tick(0, Some(next)).unwrap();
            assert_eq!(
                after.active_window_spaces.get(&WindowServerId::new(7)),
                Some(&SpaceId::new(expected))
            );
        }
    }
}

#[test]
fn failed_membership_and_first_empty_wake_sample_preserve_windows_until_complete() {
    let mut rig = Rig::new();
    let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    rig.membership(1, &[7]);
    rig.membership(2, &[8]);
    rig.tick(0, Some(base.clone())).unwrap();
    window_server::set_space_membership_query_failed(1, true);
    rig.membership(2, &[]);
    let failed = rig.tick(0, Some(base.clone())).unwrap();
    assert!(!failed.membership_complete);
    assert_eq!(
        failed.active_window_spaces,
        HashMap::from_iter([(WindowServerId::new(7), SpaceId::new(1))])
    );
    window_server::set_space_membership_query_failed(1, false);
    rig.event(Event::SystemWillSleep);
    rig.event(Event::SystemDidWake);
    rig.membership(1, &[]);
    assert!(rig.tick(0, Some(base.clone())).is_none());
    let wake = rig.tick(1, Some(base.clone())).unwrap();
    assert!(!wake.membership_complete);
    assert_eq!(wake.active_window_spaces, failed.active_window_spaces);
    let complete = rig.tick(2, Some(base)).unwrap();
    assert!(complete.membership_complete);
    assert!(
        complete.active_window_spaces.is_empty(),
        "a real close, including the last window, must eventually be observed"
    );
}

#[test]
fn native_membership_notifications_coalesce_with_a_queued_unchanged_topology_sample() {
    for notification in [
        Event::SpaceInventoryChanged,
        Event::ReconcileWindowSpaces,
        Event::WindowServerDestroyed(WindowServerId::new(7), SpaceId::new(1)),
    ] {
        let mut rig = Rig::new();
        let base = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
        rig.membership(1, &[7]);
        rig.membership(2, &[]);
        rig.tick(0, Some(base.clone())).unwrap();
        rig.native_home(7, Some(2));
        rig.membership(1, &[]);
        rig.membership(2, &[7]);
        rig.event(Event::ScreenRefreshRequested);
        rig.event(notification);
        let after = rig.tick(0, Some(base)).unwrap();
        assert_eq!(
            after.active_window_spaces.get(&WindowServerId::new(7)),
            Some(&SpaceId::new(2))
        );
        assert!(!after.display_set_changed && !after.should_force_refresh_layout);
        assert!(
            rig.notifications().is_empty(),
            "a native move requests a full snapshot rather than forwarding a stale destroy"
        );
    }
}

#[test]
fn resizing_during_a_native_space_switch_preserves_both_workspace_catalogs() {
    let mut rig = Rig::new();
    let mut base = sample(vec![screen(1, "left", 1)]);
    base.inventory.get_mut("left").unwrap().push(SpaceId::new(2));
    let initial = rig.tick(0, Some(base.clone())).unwrap();
    let mut reactor = Reactor::new_for_test(crate::layout_engine::LayoutEngine::new(
        &Default::default(),
        &Default::default(),
    ));
    reactor.handle_events(vec![reactor::Event::SpaceStateChanged(initial)]);
    let a = reactor.test_workspace_ids(SpaceId::new(1));
    let b = reactor.test_workspace_ids(SpaceId::new(2));
    base.screens[0].space = Some(SpaceId::new(2));
    base.screens[0].frame.size.width = 1200.0;
    assert!(rig.tick(0, Some(base.clone())).is_none());
    let after = rig.tick(1, Some(base)).unwrap();
    assert!(after.space_remaps.is_empty());
    reactor.handle_events(vec![reactor::Event::SpaceStateChanged(after)]);
    assert_eq!(reactor.test_workspace_ids(SpaceId::new(1)), a);
    assert_eq!(reactor.test_workspace_ids(SpaceId::new(2)), b);
}

#[test]
fn removing_native_desktops_during_display_changes_keeps_one_workspace_catalog() {
    use crate::common::config::{VirtualWorkspaceSettings, WorkspaceMode};

    let settings = VirtualWorkspaceSettings {
        mode: WorkspaceMode::Global,
        default_workspace_count: 4,
        workspace_names: (1..=4).map(|index| index.to_string()).collect(),
        ..Default::default()
    };
    let mut rig = Rig::new();
    let mut reactor = Reactor::new_for_test(crate::layout_engine::LayoutEngine::new(
        &settings,
        &Default::default(),
    ));
    let mut snapshot = sample(vec![screen(1, "laptop", 1)]);
    snapshot.inventory.insert("laptop".into(), (1..=3).map(SpaceId::new).collect());
    for id in [3, 1, 2] {
        snapshot.screens[0].space = Some(SpaceId::new(id));
        let accepted = rig.tick(0, Some(snapshot.clone())).unwrap();
        reactor.handle_events(vec![reactor::Event::SpaceStateChanged(accepted)]);
    }
    let expected = reactor.query_workspaces(None);
    assert_eq!(expected.len(), 4);
    for id in [1, 3] {
        snapshot.inventory.get_mut("laptop").unwrap().retain(|space| space.get() != id);
        snapshot.screens[0].frame.size.width += 50.;
        assert!(rig.tick(0, Some(snapshot.clone())).is_none());
        let accepted = rig.tick(1, Some(snapshot.clone())).unwrap();
        reactor.handle_events(vec![reactor::Event::SpaceStateChanged(accepted)]);
        let actual = reactor.query_workspaces(None);
        assert_eq!(actual.len(), 4);
        for (index, (actual, expected)) in actual.iter().zip(&expected).enumerate() {
            assert_eq!(actual.index, index);
            assert_eq!(actual.name, settings.workspace_names[index]);
            assert_eq!(actual.workspace_id, expected.workspace_id);
            assert_eq!(actual.is_active, expected.is_active);
        }
    }
}

#[test]
fn queued_active_space_notification_waits_for_a_real_switch_or_bounded_membership_refresh() {
    for changed_space in [true, false] {
        let mut rig = Rig::new();
        let mut base = sample(vec![screen(1, "laptop", 1)]);
        base.inventory.get_mut("laptop").unwrap().push(SpaceId::new(2));
        rig.membership(1, &[7]);
        let before = rig.tick(0, Some(base.clone())).unwrap();
        rig.event(Event::ScreenRefreshRequested);
        rig.event(Event::ActiveSpaceChanged);
        assert!(matches!(rig.notifications().as_slice(), [
            reactor::Event::TopologyInvalidated(_)
        ]));
        rig.membership(1, &[]);
        rig.membership(2, &[7]);
        for attempt in 0..REFRESH_MAX_RETRIES {
            assert!(rig.tick(attempt, Some(base.clone())).is_none());
        }
        let mut next = base;
        if changed_space {
            next.screens[0].space = Some(SpaceId::new(2));
        }
        let after = rig
            .tick(
                if changed_space {
                    1
                } else {
                    REFRESH_MAX_RETRIES
                },
                Some(next),
            )
            .unwrap();
        assert!(after.space_remaps.is_empty());
        assert!(!after.display_set_changed && !after.should_force_refresh_layout);
        assert_eq!(
            rig.actor.state.last_user_space_by_display.get("laptop"),
            Some(&SpaceId::new(if changed_space { 2 } else { 1 }))
        );
        assert_eq!(
            after.active_window_spaces.get(&WindowServerId::new(7)),
            changed_space.then_some(&SpaceId::new(2))
        );
        assert_eq!(after.screens[0].display_uuid, before.screens[0].display_uuid);
        assert!(rig.notifications().is_empty());
    }
}

#[test]
fn membership_changes_preserve_queued_geometry_authority() {
    use crate::actor::app::{AppThreadHandle, Request, WindowId};
    let mut rig = Rig::new();
    let native = sample(vec![screen(1, "left", 1), screen(2, "right", 2)]);
    rig.membership(1, &[7]);
    rig.membership(2, &[]);
    let before = rig.tick(0, Some(native.clone())).unwrap();
    let (mut producer, mut requests) = AppThreadHandle::channel();
    producer.set_topology_authority(&rig.actor.topology_guard(), before.revision);
    producer
        .send(Request::set_window_frame(
            WindowId::new(1, 1),
            CGRect::ZERO,
            Default::default(),
            false,
        ))
        .unwrap();
    let queued = requests.try_recv().unwrap().1;
    rig.membership(1, &[]);
    rig.membership(2, &[7]);
    let after = rig.tick(0, Some(native.clone())).unwrap();
    assert!(after.revision > before.revision);
    assert_eq!(
        after.active_window_spaces[&WindowServerId::new(7)],
        SpaceId::new(2)
    );
    assert!(queued.authorized().is_some());
    assert!(producer.can_write_frames());
    let duplicate = rig.tick(0, Some(native)).unwrap();
    assert_eq!(duplicate.revision, after.revision);
    assert!(producer.can_write_frames());
}

/// A desktop switch rift makes through the scripting addition is visible at
/// once, so a refresh forwards it before Dock posts the notification for it.
/// The notification then supersedes that forward -- the reactor drops a
/// snapshot older than the invalidation -- and the one that replaces it must
/// not wait for a change already sent. It used to come only when the retries
/// ran out, and for a second and a half the reactor kept the desktop it had
/// left: focus-warps' `--follow` and arrival cases (FO-02, FO-04).
#[test]
fn a_switch_forwarded_before_its_notification_is_forwarded_again_at_once() {
    let mut rig = Rig::new();
    let mut native = sample(vec![screen(1, "display", 1)]);
    native.inventory.get_mut("display").unwrap().push(SpaceId::new(2));
    let before = rig.tick(0, Some(native.clone())).unwrap();
    // The addition switches, and a refresh sees it before Dock says so.
    native.screens[0].space = Some(SpaceId::new(2));
    let switched = rig.tick(0, Some(native.clone())).unwrap();
    assert!(switched.revision > before.revision);
    let _ = rig.notifications();

    rig.event(Event::ActiveSpaceChanged);
    let invalidated = rig
        .notifications()
        .into_iter()
        .find_map(|event| match event {
            reactor::Event::TopologyInvalidated(revision) => Some(revision),
            _ => None,
        })
        .expect("the notification still revokes queued geometry");
    assert!(
        invalidated > switched.revision,
        "and supersedes the forward the reactor may not have read"
    );
    let again = rig
        .tick(0, Some(native))
        .expect("forwarded again at the first refresh, not after the retries");
    assert!(again.revision >= invalidated, "under the new revision");
    assert_eq!(again.screens[0].space, Some(SpaceId::new(2)));
}

#[test]
fn a_space_switch_revokes_queued_geometry_before_the_reactor_receives_it() {
    use crate::actor::app::{AppThreadHandle, Request, WindowId};
    for notify in [false, true] {
        let mut rig = Rig::new();
        let mut native = sample(vec![screen(1, "display", 1)]);
        native.inventory.get_mut("display").unwrap().push(SpaceId::new(2));
        let before = rig.tick(0, Some(native.clone())).unwrap();
        let (mut producer, mut requests) = AppThreadHandle::channel();
        producer.set_topology_authority(&rig.actor.topology_guard(), before.revision);
        let old = producer.clone();
        let request = || {
            Request::set_window_frame(WindowId::new(1, 1), CGRect::ZERO, Default::default(), false)
        };
        old.send(request()).unwrap();
        let queued = requests.try_recv().unwrap().1;
        if notify {
            rig.event(Event::ActiveSpaceChanged);
            assert!(
                !producer.can_write_frames(),
                "the switch signal revokes old producers before sampling"
            );
        }
        native.screens[0].space = Some(SpaceId::new(2));
        let after = rig.tick(0, Some(native.clone())).unwrap();
        assert!(
            queued.authorized().is_none(),
            "a published Space switch must revoke already queued geometry"
        );
        old.send(request()).unwrap();
        assert!(requests.try_recv().unwrap().1.authorized().is_none());
        producer.set_topology_authority(&rig.actor.topology_guard(), after.revision);
        producer.send(request()).unwrap();
        assert!(requests.try_recv().unwrap().1.authorized().is_some());
        let unchanged = rig.tick(0, Some(native)).unwrap();
        assert_eq!(after.revision, unchanged.revision);
        assert!(
            producer.can_write_frames(),
            "unchanged samples must preserve presentation authority"
        );
    }
}

#[test]
fn native_space_destruction_is_forwarded_only_after_topology_corroborates_it() {
    let mut rig = Rig::new();
    let fullscreen = SpaceId::new(0x400000001);
    let mut initial = sample(vec![screen(1, "left", 1)]);
    initial.inventory.get_mut("left").unwrap().push(fullscreen);
    rig.tick(0, Some(initial.clone())).unwrap();
    // Hold the event until sampling is safe; the test supplies native snapshots,
    // while production owns quarantine, retry, acceptance and delta forwarding.
    rig.event(Event::SystemWillSleep);
    rig.event(Event::SpaceDestroyed(fullscreen));
    assert!(rig.tick(0, Some(initial.clone())).is_none());
    rig.event(Event::SystemDidWake);
    rig.tick(0, Some(initial.clone()));
    let still_present = rig.tick(0, Some(initial)).unwrap();
    assert!(still_present.destroyed_spaces.is_empty());
    let missing = sample(vec![screen(1, "left", 1)]);
    let destroyed = rig.tick(0, Some(missing.clone())).unwrap();
    assert!(destroyed.destroyed_spaces.contains(&fullscreen));
    assert!(!destroyed.fullscreen_spaces.contains(&fullscreen));
    let next = rig.tick(0, Some(missing)).unwrap();
    assert!(
        next.destroyed_spaces.is_empty(),
        "destruction deltas are consumed once"
    );
}

#[test]
fn transient_app_switch_spaces_do_not_revoke_scrolling_geometry() {
    use crate::actor::app::{AppThreadHandle, Request, WindowId};

    // Test IDs model user, fullscreen, and other native Space types.
    for transient in [SpaceId::new(4212), SpaceId::new(0x800000001)] {
        let mut rig = Rig::new();
        let native = sample(vec![screen(1, "display", 4)]);
        rig.membership(4, &[7]);
        let before = rig.tick(0, Some(native.clone())).unwrap();
        let (mut producer, mut requests) = AppThreadHandle::channel();
        producer.set_topology_authority(&rig.actor.topology_guard(), before.revision);
        let frame = CGRect::new(CGPoint::new(425., 37.), CGSize::new(1100., 945.));
        producer
            .send(Request::set_window_frame(
                WindowId::new(1, 7),
                frame,
                Default::default(),
                false,
            ))
            .unwrap();
        let queued = requests.try_recv().unwrap().1;

        // Logged Cmd+Tab sequence: transient Space creation, unchanged desktop,
        // then destruction while scrolling frames are still queued.
        // Buffer the callback's native query so Rig supplies the accepted sample.
        rig.actor.state.sleeping = true;
        rig.event(Event::SpaceCreated(transient));
        rig.actor.state.sleeping = false;
        rig.tick(0, Some(native.clone())).unwrap();
        rig.actor.state.sleeping = true;
        rig.event(Event::SpaceDestroyed(transient));
        rig.actor.state.sleeping = false;
        let after = rig.tick(0, Some(native.clone())).unwrap();
        assert!(
            queued.authorized().is_some(),
            "app switching revoked an in-flight frame"
        );
        assert!(
            producer.can_write_frames(),
            "the scrolling producer lost authority"
        );
        assert!(
            after.destroyed_spaces.is_empty(),
            "transient Space leaked into desktop topology"
        );
        assert_eq!(after.revision, before.revision);
        assert!(rig.notifications().is_empty());
        let next = rig.tick(0, Some(native.clone())).unwrap();
        assert!(next.destroyed_spaces.is_empty());
        assert!(rig.actor.state.destroyed_spaces.is_empty());
        if transient.get() >= 0x800000000 {
            let mut internal = native.clone();
            internal.inventory.get_mut("display").unwrap().push(transient);
            let observed = rig.tick(0, Some(internal)).unwrap();
            assert_eq!(observed.display_space_ids, before.display_space_ids);
            assert!(observed.fullscreen_spaces.is_empty());
            assert_eq!(observed.revision, before.revision);
        }
    }
}

/// A sample with each display's desktops stated, in the window server's
/// order: `(screen, display, shown, desktops)`.
fn listed(displays: &[(u32, &str, u64, &[u64])]) -> NativeSnapshot {
    let mut snapshot = sample(
        displays
            .iter()
            .map(|(id, display, shown, _)| screen(*id, display, *shown))
            .collect(),
    );
    snapshot.inventory = displays
        .iter()
        .map(|(_, display, _, desktops)| {
            (
                display.to_string(),
                desktops.iter().copied().map(SpaceId::new).collect(),
            )
        })
        .collect();
    snapshot
}

/// Forwarded once two identical samples settle a change, as the actor
/// requires of any change of desktop identity.
fn settle(rig: &mut Rig, snapshot: NativeSnapshot) -> ForwardedSpaceState {
    match rig.tick(0, Some(snapshot.clone())) {
        Some(forwarded) => forwarded,
        None => rig.tick(1, Some(snapshot)).expect("a settled sample is forwarded"),
    }
}

/// The menu-bar display is stated by the test rather than read off the
/// machine the suite runs on, so `Event::ActiveDisplayChanged` can be driven
/// through its own handler instead of reaching past it to
/// `handle_active_display_changed_for` (SP-15: one code path under test).
#[test]
fn active_display_changed_reads_the_stated_menu_bar_display() {
    let mut rig = Rig::new();
    rig.tick(
        0,
        Some(sample(vec![
            screen(1, "display-left", 1),
            screen(2, "display-right", 2),
        ])),
    )
    .unwrap();

    crate::sys::screen::set_active_menu_bar_display_override(Some("display-right"));
    rig.event(Event::ActiveDisplayChanged);
    crate::sys::screen::set_active_menu_bar_display_override(None);

    assert_eq!(
        rig.actor.state.active_display_uuid.as_deref(),
        Some("display-right")
    );
    assert!(
        matches!(rig.notifications().as_slice(), [reactor::Event::ActiveDisplayChanged {
            menu_bar_space: Some(space),
            ..
        }] if *space == SpaceId::new(2))
    );
}

/// A desktop macOS replaces during sleep, with every display still attached,
/// keeps its layout: the remap runs without any display change (SP-03). Space
/// 155 (stack) came back as 257 (bsp) after a night's sleep, and the fork's
/// remap needed a topology change it never saw. Upstream's identity rules
/// pair a lone vanished desktop with a lone new one on the same display.
#[test]
fn desktop_replaced_during_sleep_is_remapped_without_a_topology_change() {
    let mut rig = Rig::new();
    let before = listed(&[
        (1, "builtin", 155, &[155, 5]),
        (2, "external", 143, &[215, 143, 136]),
    ]);
    settle(&mut rig, before);

    rig.event(Event::SystemWillSleep);
    rig.event(Event::SystemDidWake);
    let after = settle(
        &mut rig,
        listed(&[
            (1, "builtin", 257, &[257, 5]),
            (2, "external", 143, &[215, 143, 136]),
        ]),
    );

    assert!(!after.display_set_changed, "both displays stayed attached");
    assert_eq!(after.space_remaps, vec![(SpaceId::new(155), SpaceId::new(257))]);
}

/// A desktop that was merely switched away from has not been replaced (SP-04).
#[test]
fn switching_to_another_listed_desktop_is_not_a_replacement() {
    let mut rig = Rig::new();
    settle(&mut rig, listed(&[(1, "builtin", 155, &[155, 5])]));
    rig.event(Event::ActiveSpaceChanged);
    let after = settle(&mut rig, listed(&[(1, "builtin", 5, &[155, 5])]));
    assert!(after.space_remaps.is_empty());
}

/// A desktop that moved to the *other* display has not been replaced (SP-04).
///
/// It is still listed, only somewhere else, so it reads as present and
/// nothing is remapped. Recorded traces have a desktop change display twenty
/// times in one clamshell session and fifteen in the abuse run, so this is
/// the common case, not the corner. The lists are trusted against each other
/// because they arrive together: `CGSCopyManagedDisplaySpaces` answers for
/// every display in one call. Desktops change display only with a physical
/// reconfiguration, which the actor is told of first.
#[test]
fn a_desktop_that_moved_to_the_other_display_is_not_a_replacement() {
    let mut rig = Rig::new();
    settle(
        &mut rig,
        listed(&[
            (1, "builtin", 155, &[155, 5]),
            (2, "external", 143, &[143, 136]),
        ]),
    );
    rig.event(Event::DisplayReconfigured {
        display_id: 2,
        flags: DisplayReconfigFlags::MOVED,
    });
    let after = settle(
        &mut rig,
        listed(&[
            (1, "builtin", 257, &[257, 5]),
            (2, "external", 143, &[143, 136, 155]),
        ]),
    );
    assert_eq!(
        after.space_remaps,
        vec![],
        "a desktop that changed display was taken for a destroyed one, and its layout \
         remapped onto the desktop shown in its place"
    );
}

/// The same move, caught at the moment the other display is *showing* it,
/// with the lists not yet listing it anywhere (SP-04). The fork guarded this
/// with an ownership check; upstream refuses the sample outright, since a
/// display showing a desktop its own list does not hold is no snapshot to
/// draw any conclusion from, and forwards nothing until a coherent one comes.
#[test]
fn a_desktop_the_other_display_is_now_showing_is_not_a_replacement() {
    let mut rig = Rig::new();
    let first = settle(
        &mut rig,
        listed(&[(1, "builtin", 155, &[155, 5]), (2, "external", 143, &[143])]),
    );
    let torn = listed(&[(1, "builtin", 257, &[257, 5]), (2, "external", 155, &[143])]);
    for attempt in 0..=REFRESH_MAX_RETRIES {
        assert!(
            rig.tick(attempt, Some(torn.clone())).is_none(),
            "a desktop another display is showing right now was taken for destroyed"
        );
    }
    assert_eq!(
        rig.actor.state.last_forwarded.as_ref().unwrap().revision,
        first.revision
    );
}

/// A sample that does not list the display at all cannot claim a
/// replacement: the old desktop being absent from a list that is itself
/// missing says nothing (SP-04).
#[test]
fn a_snapshot_that_does_not_list_the_display_cannot_claim_a_replacement() {
    let mut rig = Rig::new();
    settle(&mut rig, listed(&[(1, "builtin", 155, &[155, 5])]));
    let mut unanswered = listed(&[(1, "builtin", 257, &[])]);
    unanswered.inventory.clear();
    for attempt in 0..=REFRESH_MAX_RETRIES {
        assert!(rig.tick(attempt, Some(unanswered.clone())).is_none());
    }
    assert!(
        rig.actor
            .state
            .last_forwarded
            .as_ref()
            .is_some_and(|forwarded| forwarded.space_remaps.is_empty())
    );
}

/// A snapshot too incomplete to tell a desktop switch from a desktop
/// replacement used to answer the question anyway, by writing the desktop the
/// display was showing into the history on its way past; the next snapshot --
/// the one that could have told them apart -- then saw nothing to remap, and
/// the replaced desktop's layout was gone for good (SP-05). The history waits
/// for a snapshot that can be trusted.
#[test]
fn an_untrusted_snapshot_does_not_cost_the_remap_that_follows_it() {
    let mut rig = Rig::new();
    settle(&mut rig, listed(&[(1, "builtin", 155, &[155, 5])]));

    // The window server has not answered for the display yet.
    let mut unanswered = listed(&[(1, "builtin", 257, &[])]);
    unanswered.inventory.clear();
    assert!(
        rig.tick(0, Some(unanswered)).is_none(),
        "nothing can be concluded yet"
    );
    assert_eq!(
        rig.actor.state.last_user_space_by_display.get("builtin"),
        Some(&SpaceId::new(155)),
        "and nothing is concluded"
    );

    // Now it answers, and the desktop the display was showing is not in the
    // list: it was replaced, not switched away from.
    let after = settle(
        &mut rig,
        listed(&[(1, "builtin", 257, &[257, 5]), (2, "external", 77, &[77])]),
    );
    assert_eq!(after.space_remaps, vec![(SpaceId::new(155), SpaceId::new(257))]);
}

/// The display record walks each display's desktops in the window server's
/// order -- a stand-in goes where the desktop it stands in for stood -- and
/// that order is not the one `display_space_ids` is sorted into (DC-15).
#[test]
fn the_snapshot_keeps_each_displays_desktops_in_mission_control_order() {
    let mut rig = Rig::new();
    let forwarded = settle(
        &mut rig,
        listed(&[
            (1, "builtin", 155, &[155, 5, 90]),
            (2, "external", 143, &[143, 7]),
        ]),
    );
    assert_eq!(
        forwarded.display_space_order.get("builtin"),
        Some(&vec![SpaceId::new(155), SpaceId::new(5), SpaceId::new(90)])
    );
    assert_eq!(
        forwarded.display_space_ids.get("builtin"),
        Some(&vec![SpaceId::new(5), SpaceId::new(90), SpaceId::new(155)]),
        "while the ids are still sorted for everything that compares them"
    );
}

/// A desktop rift made through the scripting addition is its display's own
/// from the start. Taken for a replacement instead, two stand-ins made as the
/// main display was taken over read as two new desktops beside the one macOS
/// destroyed, every later sample was ambiguous, and nothing was forwarded
/// again (DC-52).
#[test]
fn a_desktop_rift_made_is_not_read_as_an_ambiguous_replacement() {
    let mut rig = Rig::new();
    settle(&mut rig, listed(&[(1, "builtin", 1, &[1, 5])]));
    // macOS destroyed 1; rift made 30 and 31 for its windows.
    rig.event(Event::SpaceMadeByRift {
        space: SpaceId::new(30),
        display: "builtin".into(),
    });
    rig.event(Event::SpaceMadeByRift {
        space: SpaceId::new(31),
        display: "builtin".into(),
    });
    let after = settle(&mut rig, listed(&[(1, "builtin", 30, &[30, 31, 5])]));
    assert!(
        after.space_remaps.is_empty(),
        "rift's own desktops replace nothing: {:?}",
        after.space_remaps
    );
}

/// The first snapshot after a wake or an unlock says it ends the lifecycle
/// quarantine; later ones do not. The standby-lock harness reads it as proof
/// that rift's session gate shut and opened again (DC-51).
#[test]
fn the_snapshot_after_an_unlock_says_it_releases_the_lifecycle_quarantine() {
    let mut rig = Rig::new();
    let first = settle(&mut rig, listed(&[(1, "builtin", 1, &[1])]));
    assert!(!first.releases_lifecycle_refresh_quarantine);
    rig.event(Event::SessionDidResignActive);
    rig.event(Event::SessionDidBecomeActive);
    let _ = rig.notifications();
    let released = settle(&mut rig, listed(&[(1, "builtin", 2, &[1, 2])]));
    assert!(released.releases_lifecycle_refresh_quarantine);
    rig.event(Event::ActiveSpaceChanged);
    let later = settle(&mut rig, listed(&[(1, "builtin", 1, &[1, 2])]));
    assert!(!later.releases_lifecycle_refresh_quarantine);
}

fn names(pairs: &[(u64, &str)]) -> HashMap<SpaceId, crate::sys::screen::DesktopName> {
    pairs
        .iter()
        .map(|(space, uuid)| (SpaceId::new(*space), crate::sys::screen::DesktopName::new(*uuid)))
        .collect()
}

/// macOS retires a leaving display's desktop and revives it, under its old
/// name and a new id, when the display comes back. Two coming back at once
/// leave the same-display guess nothing it can pair -- the sample used to be
/// refused as ambiguous -- and the names pair each with its own.
#[test]
fn a_returning_displays_desktops_are_paired_by_name() {
    let mut rig = Rig::new();
    let mut before = listed(&[(1, "builtin", 1, &[1, 5]), (2, "external", 15, &[15, 16])]);
    before.names = names(&[(1, "B1"), (5, "B5"), (15, "E1"), (16, "E2")]);
    settle(&mut rig, before);

    rig.event(Event::DisplayReconfigured {
        display_id: 2,
        flags: DisplayReconfigFlags::ADD,
    });
    let mut back = listed(&[(1, "builtin", 1, &[1, 5]), (2, "external", 27, &[27, 28])]);
    back.names = names(&[(1, "B1"), (5, "B5"), (27, "E1"), (28, "E2")]);
    let after = settle(&mut rig, back);
    assert_eq!(after.space_remaps, vec![
        (SpaceId::new(15), SpaceId::new(27)),
        (SpaceId::new(16), SpaceId::new(28)),
    ]);
    assert_eq!(
        after.space_names.get(&SpaceId::new(27)).map(|name| name.uuid.as_str()),
        Some("E1")
    );
}

/// The same-display guess pairs a lone vanished desktop with a lone new one.
/// When the new one's name says it is a desktop that went away earlier --
/// revived here because macOS revives by name, wherever the desktop is
/// wanted -- it is that desktop, and replaced nothing.
#[test]
fn a_name_overrules_the_same_display_guess() {
    let mut rig = Rig::new();
    let mut before = listed(&[(1, "builtin", 155, &[155, 5]), (2, "external", 99, &[99])]);
    before.names = names(&[(155, "LAPTOP"), (5, "FIVE"), (99, "OTHER")]);
    settle(&mut rig, before);
    let mut away = listed(&[(1, "builtin", 155, &[155, 5])]);
    away.names = names(&[(155, "LAPTOP"), (5, "FIVE")]);
    settle(&mut rig, away);

    rig.event(Event::SystemWillSleep);
    rig.event(Event::SystemDidWake);
    let mut after = listed(&[(1, "builtin", 257, &[257, 5])]);
    after.names = names(&[(257, "OTHER"), (5, "FIVE")]);
    let after = settle(&mut rig, after);
    assert_eq!(
        after.space_remaps,
        vec![(SpaceId::new(99), SpaceId::new(257))],
        "the desktop is the one of its name, not the one it was shown in place of"
    );
}

/// A desktop renumbered twice in a session is paired with its latest id each
/// time, not with the id it had first.
#[test]
fn a_desktop_renumbered_twice_pairs_with_its_latest_id() {
    let mut rig = Rig::new();
    for shown in [155, 257, 301] {
        let mut sample = listed(&[(1, "builtin", shown, &[shown, 5])]);
        sample.names = names(&[(shown, "LAPTOP"), (5, "FIVE")]);
        rig.event(Event::SystemWillSleep);
        rig.event(Event::SystemDidWake);
        let after = settle(&mut rig, sample);
        let expected = match shown {
            257 => vec![(SpaceId::new(155), SpaceId::new(257))],
            301 => vec![(SpaceId::new(257), SpaceId::new(301))],
            _ => vec![],
        };
        assert_eq!(after.space_remaps, expected, "{shown}");
    }
}

/// Recorded live. A display went home with desktops the other one's history
/// listed, so that history stopped being updated; one of them was then closed,
/// and two desktops made one after the other. The second read as two
/// replacing one, and every sample after it was refused: no layout command
/// worked again until rift was restarted.
#[test]
fn desktops_made_after_one_is_closed_are_not_read_as_replacing_it() {
    let mut rig = Rig::new();
    settle(
        &mut rig,
        listed(&[
            (3, "external", 200, &[200, 282, 417]),
            (1, "builtin", 602, &[602]),
        ]),
    );
    // Desktops change displays only with a physical reconfiguration.
    rig.event(Event::DisplayReconfigured {
        display_id: 3,
        flags: DisplayReconfigFlags::ADD,
    });
    for (external, builtin) in [
        (&[200][..], &[602, 282, 417][..]),
        (&[200], &[602, 417]),
        (&[200, 605], &[602, 417]),
        (&[200, 605, 608], &[602, 417]),
        (&[200, 605, 608, 609, 610], &[602, 417]),
    ] {
        let after = settle(
            &mut rig,
            listed(&[(3, "external", 200, external), (1, "builtin", 602, builtin)]),
        );
        assert!(after.space_remaps.is_empty(), "{:?}", after.space_remaps);
    }
}

/// Two desktops gone and one new, with no name to pair them by, may be a
/// transition, so one burst of retries refuses it. Still there in the next, it
/// is accepted with nothing paired, and what follows is judged against it.
#[test]
fn an_ambiguous_replacement_that_lasts_is_accepted_unpaired() {
    let mut rig = Rig::new();
    settle(&mut rig, listed(&[(1, "builtin", 1, &[1, 3])]));
    let replaced = listed(&[(1, "builtin", 4, &[4])]);
    for attempt in 0..=REFRESH_MAX_RETRIES {
        assert!(rig.tick(attempt, Some(replaced.clone())).is_none());
    }
    let after = settle(&mut rig, replaced);
    assert!(after.space_remaps.is_empty(), "{:?}", after.space_remaps);

    let next = settle(&mut rig, listed(&[(1, "builtin", 5, &[5])]));
    assert_eq!(next.space_remaps, vec![(SpaceId::new(4), SpaceId::new(5))]);
}
