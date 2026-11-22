use objc2_core_foundation::{CGPoint, CGRect, CGSize};

use super::matcher::MatchScope;
use super::*;
use crate::actor::app::WindowInfo;
use crate::common::config::LayoutMode;
use crate::layout_engine::systems::WindowQuery;
use crate::layout_engine::{LayoutEvent, LayoutSystemKind};
use crate::model::VirtualWorkspace;
use crate::model::virtual_workspace::WorkspaceTransferReason;
use crate::sys::window_server::WindowServerId;

type Inventory<'a> = &'a [(&'a str, &'a [SpaceId])];

const LEGACY_V2: &str = r#"{"workspace_layouts":(map:{((901),(idx:3,version:1)):(configurations:{(width:1200,height:800):(idx:1,version:1)},active_size:(width:1200,height:800),last_saved:None),((901),(idx:1,version:1)):(configurations:{(width:1600,height:1000):(idx:2,version:1),(width:1200,height:800):(idx:1,version:1)},active_size:(width:1200,height:800),last_saved:Some((idx:1,version:1))),((901),(idx:2,version:1)):(configurations:{(width:1200,height:800):(idx:1,version:1)},active_size:(width:1200,height:800),last_saved:None),((901),(idx:4,version:1)):(configurations:{(width:1200,height:800):(idx:1,version:1)},active_size:(width:1200,height:800),last_saved:None)}),"schema_version":2,"floating":(floating_windows:[(pid:9,idx:3)],last_floating_focus:None),"floating_positions":(positions:{((901),(idx:1,version:1),(pid:9,idx:3)):(origin:(x:12.0,y:34.0),size:(width:400.0,height:300.0))}),"virtual_workspace_manager":(workspaces:[(value:None,version:0),(value:Some((name:"Main",space:(901),last_focused:Some((pid:9,idx:2)),layout_system:stack((inner:(tree:(map:(map:[(value:None,version:0),(value:Some((parent:None,prev_sibling:None,next_sibling:None,first_child:Some((idx:2,version:3)),last_child:Some((idx:3,version:1)))),version:1),(value:Some((parent:Some((idx:1,version:1)),prev_sibling:None,next_sibling:Some((idx:3,version:1)),first_child:None,last_child:None)),version:3),(value:Some((parent:Some((idx:1,version:1)),prev_sibling:Some((idx:2,version:3)),next_sibling:None,first_child:None,last_child:None)),version:1),(value:Some((parent:None,prev_sibling:None,next_sibling:None,first_child:Some((idx:6,version:3)),last_child:Some((idx:5,version:3)))),version:1),(value:Some((parent:Some((idx:4,version:1)),prev_sibling:Some((idx:6,version:3)),next_sibling:None,first_child:None,last_child:None)),version:3),(value:Some((parent:Some((idx:4,version:1)),prev_sibling:None,next_sibling:Some((idx:5,version:3)),first_child:None,last_child:None)),version:3)]),data:(selection:(nodes:[(value:None,version:0),(value:Some((selected_child:(idx:3,version:1),stop_here:false)),version:1),(value:None,version:0),(value:None,version:0),(value:Some((selected_child:(idx:6,version:3),stop_here:false)),version:1)]),layout:(info:[(value:None,version:0),(value:Some((size:0.0,total:1.0,kind:vertical_stack,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1),(value:Some((size:0.5,total:0.0,kind:horizontal,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:3),(value:Some((size:0.5,total:0.0,kind:horizontal,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1),(value:Some((size:0.0,total:2.0,kind:vertical_stack,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1),(value:Some((size:1.0,total:0.0,kind:horizontal,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:3),(value:Some((size:1.0,total:0.0,kind:horizontal,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:3)]),window:(windows:[(value:None,version:0),(value:None,version:0),(value:Some((pid:9,idx:1)),version:3),(value:Some((pid:9,idx:2)),version:1),(value:None,version:0),(value:Some((pid:9,idx:2)),version:3),(value:Some((pid:9,idx:1)),version:3)],window_nodes:{(pid:9,idx:1):([(layout:(idx:1,version:1),node:(idx:2,version:3)),(layout:(idx:2,version:1),node:(idx:6,version:3))]),(pid:9,idx:2):([(layout:(idx:1,version:1),node:(idx:3,version:1)),(layout:(idx:2,version:1),node:(idx:5,version:3))])}))),layout_roots:[(value:None,version:0),(value:Some((Some((idx:1,version:1)),"layout_root")),version:1),(value:Some((Some((idx:4,version:1)),"layout_root")),version:1)]),default_orientation:perpendicular)),layout_mode:stack)),version:1),(value:Some((name:"Development",space:(901),last_focused:None,layout_system:stack((inner:(tree:(map:(map:[(value:None,version:0),(value:Some((parent:None,prev_sibling:None,next_sibling:None,first_child:None,last_child:None)),version:1)]),data:(selection:(nodes:[(value:None,version:0)]),layout:(info:[(value:None,version:0),(value:Some((size:0.0,total:0.0,kind:vertical_stack,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1)]),window:(windows:[(value:None,version:0)],window_nodes:{}))),layout_roots:[(value:None,version:0),(value:Some((Some((idx:1,version:1)),"layout_root")),version:1)]),default_orientation:perpendicular)),layout_mode:stack)),version:1),(value:Some((name:"Communication",space:(901),last_focused:None,layout_system:stack((inner:(tree:(map:(map:[(value:None,version:0),(value:Some((parent:None,prev_sibling:None,next_sibling:None,first_child:None,last_child:None)),version:1)]),data:(selection:(nodes:[(value:None,version:0)]),layout:(info:[(value:None,version:0),(value:Some((size:0.0,total:0.0,kind:vertical_stack,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1)]),window:(windows:[(value:None,version:0)],window_nodes:{}))),layout_roots:[(value:None,version:0),(value:Some((Some((idx:1,version:1)),"layout_root")),version:1)]),default_orientation:perpendicular)),layout_mode:stack)),version:1),(value:Some((name:"Utilities",space:(901),last_focused:None,layout_system:stack((inner:(tree:(map:(map:[(value:None,version:0),(value:Some((parent:None,prev_sibling:None,next_sibling:None,first_child:None,last_child:None)),version:1)]),data:(selection:(nodes:[(value:None,version:0)]),layout:(info:[(value:None,version:0),(value:Some((size:0.0,total:0.0,kind:vertical_stack,last_ungrouped_kind:horizontal,is_fullscreen:false,is_fullscreen_within_gaps:false)),version:1)]),window:(windows:[(value:None,version:0)],window_nodes:{}))),layout_roots:[(value:None,version:0),(value:Some((Some((idx:1,version:1)),"layout_root")),version:1)]),default_orientation:perpendicular)),layout_mode:stack)),version:1)],workspaces_by_space:{(901):[(idx:1,version:1),(idx:2,version:1),(idx:3,version:1),(idx:4,version:1)]},active_workspace_per_space:{(901):(None,(idx:1,version:1))},workspace_counter:1),"space_display_map":{},"display_last_space":{},"persisted_windows":{(pid:9,idx:2):(window_server_id:Some(2),title:Some("WindowId { pid: 9, idx: 2 }"),width:400.0,height:300.0,app_id:Some("test.app")),(pid:9,idx:1):(window_server_id:Some(1),title:Some("WindowId { pid: 9, idx: 1 }"),width:400.0,height:300.0,app_id:Some("test.app")),(pid:9,idx:3):(window_server_id:Some(3),title:Some("WindowId { pid: 9, idx: 3 }"),width:400.0,height:300.0,app_id:Some("test.app"))},"saved_active_space":None}"#;

fn win(pid: pid_t, idx: u32) -> WindowId { WindowId::new(pid, idx) }

fn ws(engine: &LayoutEngine, space: SpaceId, index: usize) -> VirtualWorkspaceId {
    engine.workspaces.workspace_ids(space)[index]
}

fn evidence(window: WindowId) -> WindowFingerprint {
    WindowFingerprint {
        window_server_id: Some(10_000 + window.idx.get()),
        title: Some(format!("window {}", window.idx.get())),
        width: 800.0,
        height: 600.0,
        app_id: Some(format!("com.example.app{}", window.pid)),
    }
}

fn live_state(window: WindowId) -> WindowState {
    let saved = evidence(window);
    let frame = CGRect::new(CGPoint::new(0.0, 0.0), CGSize::new(saved.width, saved.height));
    WindowState {
        native_transient: false,
        info: WindowInfo {
            has_native_tabs: false,
            is_standard: true,
            is_root: true,
            is_minimized: false,
            is_resizable: true,
            min_size: None,
            max_size: None,
            title: saved.title.unwrap(),
            frame,
            sys_id: saved.window_server_id.map(WindowServerId::new),
            bundle_id: saved.app_id,
            path: None,
            ax_role: None,
            ax_subrole: None,
        },
        frame_monotonic: frame,
        is_manageable: true,
        manage_override: None,
    }
}

fn fresh(
    settings: &VirtualWorkspaceSettings,
    spaces: &[(SpaceId, &str)],
) -> (LayoutEngine, WindowStore) {
    let mut engine = LayoutEngine::new(settings, &LayoutSettings::default());
    let mut store = WindowStore::default();
    let all: Vec<_> = spaces.iter().map(|(space, _)| *space).collect();
    engine.workspaces.ensure_visible_spaces(&all, all.len(), |_| None);
    for (space, display) in spaces {
        let size = CGSize::new(1200.0, 800.0);
        let _ = engine.handle_event(&mut store, LayoutEvent::SpaceExposed(*space, size));
        engine.update_space_display(*space, Some(*display));
    }
    (engine, store)
}

fn open(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    id: VirtualWorkspaceId,
    window: WindowId,
) {
    let space = engine.workspaces[id].space;
    store.insert_window(window, live_state(window));
    assert!(engine.workspaces.assign_window_to_workspace(store, space, window, id));
    engine.add_window_to_layout(store, space, window);
}

/// A file saved by a session with `windows` tiled on each Space's first workspace.
fn session(settings: &VirtualWorkspaceSettings, spaces: &[(SpaceId, &str, &[WindowId])]) -> String {
    let displays: Vec<_> = spaces.iter().map(|(space, display, _)| (*space, *display)).collect();
    let (mut engine, mut store) = fresh(settings, &displays);
    for (space, _, windows) in spaces {
        let id = ws(&engine, *space, 0);
        for window in *windows {
            open(&mut engine, &mut store, id, *window);
        }
    }
    engine.serialize_to_string(&store)
}

fn boot(settings: &VirtualWorkspaceSettings, saved: &str) -> (LayoutEngine, WindowStore) {
    let mut engine = LayoutEngine::deserialize_from_str(saved).unwrap();
    engine.await_topology();
    engine.finish_loading(settings, &LayoutSettings::default()).unwrap();
    (engine, WindowStore::default())
}

fn resolve(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    current: &[(SpaceId, &str)],
    inventory: Inventory<'_>,
) {
    let size = CGSize::new(1200.0, 800.0);
    let current: Vec<_> = current.iter().map(|(s, d)| (*s, (*d).to_owned(), size)).collect();
    let inventory = inventory.iter().map(|(d, s)| ((*d).to_owned(), s.to_vec())).collect();
    engine.resolve_saved_spaces(store, &current, current.len(), &inventory);
}

fn observe(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    space: SpaceId,
    window: WindowId,
    live: &WindowFingerprint,
) -> bool {
    engine.is_restoring()
        && engine.reconcile_saved_window(store, window, live, MatchScope::Space(space))
}

fn restore(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    file: &str,
    scope: RestoreScope,
    active_space: SpaceId,
    source: RestoreSource,
) -> anyhow::Result<RestoreReport> {
    restore_on(engine, store, file, scope, active_space, source, &[active_space])
}

fn restore_on(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    file: &str,
    scope: RestoreScope,
    active_space: SpaceId,
    source: RestoreSource,
    visible: &[SpaceId],
) -> anyhow::Result<RestoreReport> {
    let path = std::env::temp_dir().join(format!(
        "rift-persistence-test-{}-{}.ron",
        std::process::id(),
        SAVE_TEMP_COUNTER.fetch_add(1, AtomicOrdering::Relaxed),
    ));
    fs::write(&path, file).unwrap();
    let request = RestoreRequest { scope, active_space, source };
    let result =
        engine.restore_layout(path.clone(), request, visible, store, &LayoutSettings::default());
    let _ = fs::remove_file(path);
    result
}

fn tree(engine: &LayoutEngine, id: VirtualWorkspaceId) -> Vec<WindowId> {
    let entry = &engine.workspaces[id];
    (entry.layout_state.all_layouts())
        .flat_map(|layout| entry.layout_system.windows(layout, WindowQuery::All))
        .collect()
}

fn with_active_space(file: String, space: SpaceId) -> String {
    file.replace(
        r#""saved_active_space":None"#,
        &format!(r#""saved_active_space":Some({})"#, space.get()),
    )
}

/// A file carrying raw floating state, as older versions wrote it.
fn with_floating(
    file: String,
    marked: &[WindowId],
    frames: &[(VirtualWorkspaceId, WindowId, CGRect)],
) -> String {
    let mut floating = FloatingManager::new();
    marked.iter().for_each(|window| floating.add_floating(*window));
    let mut positions = FloatingPositionStore::default();
    frames
        .iter()
        .for_each(|(id, window, frame)| positions.store(*id, *window, *frame));
    file.replacen(
        r#""floating":(floating_windows:[],last_floating_focus:None),"floating_positions":(positions:{})"#,
        &format!(
            r#""floating":{},"floating_positions":{}"#,
            ron::ser::to_string(&floating).unwrap(),
            ron::ser::to_string(&positions).unwrap(),
        ),
        1,
    )
}

fn assert_rejected(file: &str, message: &str) {
    let error = LayoutEngine::deserialize_from_str(file).err().expect("file must be rejected");
    assert!(error.to_string().contains(message), "{error}");
}

#[test]
fn restores_legacy_slots_and_atomically_installs_workspace_contents() {
    let per_display = VirtualWorkspaceSettings::default();
    let shared = VirtualWorkspaceSettings {
        mode: WorkspaceMode::Global,
        default_workspace_count: 2,
        workspace_names: vec!["One".into(), "Two".into()],
        ..Default::default()
    };
    let [a, b, c] = [900, 901, 902].map(SpaceId::new);
    let (w1, w2, w3) = (win(7, 1), win(7, 2), win(7, 3));
    let other = win(8, 4);
    let settings = LayoutSettings::default();

    // Format: every layout system keeps its exact structure, in files of every age.
    for (mode, tag) in [
        (LayoutMode::Traditional, "traditional"),
        (LayoutMode::Bsp, "bsp"),
        (LayoutMode::Stack, "stack"),
        (LayoutMode::MasterStack, "master_stack"),
        (LayoutMode::Scrolling, "scrolling"),
    ] {
        let (mut engine, mut store) = fresh(&per_display, &[(a, "x")]);
        let id = ws(&engine, a, 0);
        let _ = engine.switch_workspace_layout_mode(&store, a, id, mode);
        [w1, w2, w3].iter().for_each(|w| open(&mut engine, &mut store, id, *w));
        let saved = engine.serialize_to_string(&store);
        let loaded = LayoutEngine::deserialize_from_str(&saved).unwrap();
        let ron_of = |engine: &LayoutEngine| ron::ser::to_string(&engine.workspaces[id]).unwrap();
        assert_eq!(ron_of(&loaded), ron_of(&engine));

        let system = VirtualWorkspace::create_layout_system(mode, &settings);
        let current = ron::ser::to_string(&system).unwrap();
        let prefix = format!("{tag}((");
        let legacy = format!("(kind:\"{tag}\",{})", &current[prefix.len()..current.len() - 2]);
        let migrated = super::snapshot::migrate_legacy_layout_system_tags(&legacy).unwrap();
        let _: LayoutSystemKind = ron::from_str(&migrated).unwrap();
    }
    let empty = session(&per_display, &[(a, "x", &[])]);
    LayoutEngine::deserialize_from_str(&empty.replacen("\"schema_version\":5,", "", 1)).unwrap();
    assert_rejected(
        &empty.replacen("\"schema_version\":5", "\"schema_version\":6", 1),
        "newer than supported",
    );
    for version in [None, Some(1), Some(2)] {
        let header = version.map(|v| format!("\"schema_version\":{v},")).unwrap_or_default();
        let old = LEGACY_V2.replacen("\"schema_version\":2,", &header, 1);
        let mut loaded = LayoutEngine::deserialize_from_str(&old).unwrap();
        let id = loaded.workspaces.active_workspace(SpaceId::new(901)).unwrap();
        assert_eq!(loaded.workspaces[id].layout_mode, LayoutMode::Stack);
        assert_eq!(loaded.workspaces[id].layout_state.all_layouts().count(), 2);
        assert_eq!(loaded.workspaces[id].last_focused(), Some(win(9, 2)));
        loaded.workspaces[id].ensure_layout_for_size(CGSize::new(1600.0, 1000.0));
        assert_eq!(loaded.workspaces[id].layout_state.all_layouts().count(), 1);
        let canonical = loaded.serialize_to_string(&WindowStore::default());
        assert!(!canonical.contains("\"workspace_layouts\":"));
        let reloaded = LayoutEngine::deserialize_from_str(&canonical).unwrap();
        assert_eq!(reloaded.persistence.pending[&win(9, 3)].workspace, id);
        assert_eq!(
            reloaded.persistence.pending[&win(9, 3)].frame,
            Some(CGRect::new(CGPoint::new(12.0, 34.0), CGSize::new(400.0, 300.0))),
        );
    }
    let (mut engine, _) = fresh(&shared, &[(a, "x"), (b, "y")]);
    let moved = engine.workspaces.active_workspace(a).unwrap();
    engine
        .workspaces
        .transfer_workspace(moved, b, None, WorkspaceTransferReason::DisplayDeparture);
    let replacement = engine.workspaces.active_workspace(a);
    let current = ron::ser::to_string(&engine.workspaces.active_workspace_per_space).unwrap();
    let old = ron::ser::to_string(&HashMap::from_iter([
        (a, (None::<VirtualWorkspaceId>, moved)),
        (b, (None, engine.workspaces.active_workspace(b).unwrap())),
    ]))
    .unwrap();
    let file = engine.serialize_to_string(&WindowStore::default()).replacen(&current, &old, 1);
    let loaded = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert_eq!(loaded.workspaces.active_workspace(a), replacement);
    assert_eq!(
        loaded.workspaces.active_workspace_per_space[&a].remembered,
        Some(moved)
    );

    // Validation: a bad file fails whole and leaves the live engine exactly as it was.
    let good = session(&per_display, &[(a, "x", &[w1])]);
    let id = LayoutEngine::deserialize_from_str(&good).unwrap().workspaces.workspace_ids(a)[0];
    let negative = CGRect::new(CGPoint::new(0.0, 0.0), CGSize::new(-1.0, 1.0));
    assert_rejected(
        &good.replacen("width:800.0", "width:-1.0", 1),
        "invalid persisted size",
    );
    assert_rejected(
        &with_floating(good.clone(), &[], &[(id, w1, negative)]),
        "invalid floating frame",
    );
    assert_rejected(
        &LEGACY_V2.replacen("((901),", "((902),", 1),
        "invalid workspace layouts",
    );
    assert_rejected(
        &LEGACY_V2.replacen("(idx:3,version:1)", "(idx:999999,version:1)", 1),
        "invalid workspace layouts",
    );
    assert_rejected(
        &LEGACY_V2.replacen(
            "selected_child:(idx:3,version:1)",
            "selected_child:(idx:999999,version:1)",
            1,
        ),
        "layout selection references an invalid child",
    );
    let layout = good.find("layout:Some((idx:").unwrap();
    let version = layout + good[layout..].find("version:1").unwrap();
    let mut dangling = good.clone();
    dangling.replace_range(version..version + 9, "version:9999");
    assert_rejected(&dangling, "references missing layout");
    let (mut engine, mut store) = boot(&per_display, &good);
    resolve(&mut engine, &mut store, &[(a, "x")], &[("x", &[a])]);
    let before = engine.serialize_to_string(&store);
    for bad in [
        good[..good.len() - 20].to_owned(),
        good.replacen("\"schema_version\":5", "\"schema_version\":99", 1),
        good.replacen("width:800.0", "width:-1.0", 1),
    ] {
        for scope in [RestoreScope::Space, RestoreScope::Workspace] {
            let source = RestoreSource::CurrentSpace;
            assert!(restore(&mut engine, &mut store, &bad, scope, a, source).is_err());
            assert_eq!(engine.serialize_to_string(&store), before);
        }
    }

    // Restore: matched windows take saved slots, current windows stay, the rest leave no trace.
    let portable = with_active_space(
        session(&per_display, &[(a, "x", &[w1, w2]), (b, "y", &[other])]),
        a,
    );
    let (mut engine, mut store) = fresh(&per_display, &[(c, "z")]);
    let target = ws(&engine, c, 0);
    let name = engine.workspaces[target].name.clone();
    let absent = win(9, 1);
    let outsider = win(7, 2);
    open(&mut engine, &mut store, target, absent);
    open(&mut engine, &mut store, target, w1);
    let sibling = ws(&engine, c, 1);
    open(&mut engine, &mut store, sibling, outsider);
    let report = restore(
        &mut engine,
        &mut store,
        &portable,
        RestoreScope::Workspace,
        c,
        RestoreSource::SavedActiveSpace,
    )
    .unwrap();
    assert_eq!(
        (report.matched, report.unmatched, report.workspaces_replaced),
        (1, 1, 1)
    );
    assert_eq!(tree(&engine, target), [w1, absent]);
    assert_eq!(
        tree(&engine, sibling),
        [outsider],
        "a sibling's live window is not consumed"
    );
    assert_eq!(
        engine.workspaces[target].name, name,
        "contents replace, identity stays"
    );
    assert_eq!(engine.workspaces[target].space, c);
    assert!(engine.persistence.pending.is_empty());
}

#[test]
fn single_display_restore_keeps_the_surviving_desktops_catalog() {
    let settings = VirtualWorkspaceSettings {
        mode: WorkspaceMode::Global,
        default_workspace_count: 2,
        workspace_names: vec!["1".into(), "2".into()],
        ..Default::default()
    };
    let (old, current) = (SpaceId::new(801), SpaceId::new(802));
    for exposed in [true, false] {
        let mut engine = LayoutEngine::new(&settings, &LayoutSettings::default());
        engine.workspaces.ensure_visible_spaces(&[current], 1, |_| None);
        engine.workspaces.ensure_space_initialized(old);
        if exposed {
            engine.update_space_display(old, Some("display"));
        }
        engine.update_space_display(current, Some("display"));
        let expected = engine.workspaces.workspace_ids(current);
        let saved = engine.serialize_to_string(&WindowStore::default());
        let (mut engine, mut store) = boot(&settings, &saved);
        resolve(&mut engine, &mut store, &[(current, "display")], &[(
            "display",
            &[current],
        )]);
        assert_eq!(engine.workspaces.workspace_ids(current), expected);
    }
}

#[test]
fn global_single_display_restore_stays_in_the_windows_native_space() {
    let settings = VirtualWorkspaceSettings {
        mode: WorkspaceMode::Global,
        ..Default::default()
    };
    let (a, b) = (SpaceId::new(801), SpaceId::new(802));
    let window = win(80, 1);
    let file = session(&settings, &[(a, "display", &[window])]);
    for current in [a, b] {
        let (mut engine, mut store) = boot(&settings, &file);
        resolve(&mut engine, &mut store, &[(current, "display")], &[(
            "display",
            &[a, b],
        )]);
        engine.workspaces.ensure_visible_spaces(&[current], 1, |_| None);
        let target = ws(&engine, current, 0);
        open(&mut engine, &mut store, target, window);
        assert_eq!(
            observe(&mut engine, &mut store, current, window, &evidence(window)),
            current == a
        );
        assert_eq!(store.workspace_for_window(window), Some(target));
    }
}

#[cfg(feature = "pending-port")]
fn test_engine() -> LayoutEngine {
    LayoutEngine::new(
        &VirtualWorkspaceSettings::default(),
        &LayoutSettings::default(),
        None,
    )
}

#[cfg(feature = "pending-port")]
/// A desktop rift has listed workspaces for but never shown has no layout
/// state. The loader rejects a file containing one, and the save used to
/// validate the live engine against the loader's rules, so on any machine
/// with a spare desktop every heartbeat and shutdown save failed and nothing
/// was ever there to restore.
#[test]
fn save_prunes_desktops_never_shown_and_the_file_loads() {
    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let shown = SpaceId::new(31);
    let spare = SpaceId::new(57);
    let window = WindowId::new(42, 8);
    let _ = engine.handle_event(
        &mut window_store,
        LayoutEvent::SpaceExposed(shown, CGSize::new(1200.0, 800.0)),
    );
    let _ = engine.handle_event(&mut window_store, LayoutEvent::WindowAdded(shown, window));
    engine.persistence.windows.insert(window, WindowFingerprint {
        window_server_id: Some(9002),
        title: Some("Project".into()),
        width: 900.0,
        height: 700.0,
        app_id: Some("com.example.editor".into()),
    });
    // Listing is what a space query or a workspace switch on another display
    // does; it creates the workspaces without laying the desktop out.
    let _ = engine.virtual_workspace_manager.list_workspaces(spare);
    let spare_workspace = engine.virtual_workspace_manager.existing_workspaces(spare)[0].0;
    assert!(!engine.workspace_layouts.has_state(spare_workspace));

    let path = std::env::temp_dir().join(format!(
        "rift-layout-restore-test-{}-{}.ron",
        std::process::id(),
        window.idx.get()
    ));
    engine.save_current_layout(path.clone(), &window_store, Some(shown)).unwrap();
    let loaded = LayoutEngine::load(path.clone()).unwrap();
    let _ = std::fs::remove_file(path);

    assert!(loaded.restored_location_for_window(window).is_some());
    assert!(
        !loaded.virtual_workspace_manager.initialized_spaces().contains(&spare),
        "the desktop without layout state is left out of the file"
    );
    assert!(
        engine.virtual_workspace_manager.initialized_spaces().contains(&spare),
        "saving leaves the live engine's workspaces alone"
    );
}

#[cfg(feature = "pending-port")]
/// `forget_space` detaches a destroyed desktop's workspaces but leaves them in
/// the slotmap, because a stale key held anywhere else crashes the engine.
/// The save rejected exactly that state -- "workspace ... is not indexed" --
/// so the first desktop rift destroyed after a return (a stand-in, or one
/// macOS minted for the return) stopped every save for the rest of the
/// uptime. Found in the VM: autosave failing once a minute from the moment
/// rift retired desktop 174.
#[test]
fn a_forgotten_desktop_does_not_stop_the_layout_being_saved() {
    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let kept = SpaceId::new(31);
    let gone = SpaceId::new(174);
    let window = WindowId::new(42, 8);
    let stray = WindowId::new(42, 9);
    let size = CGSize::new(1200.0, 800.0);
    let _ = engine.handle_event(&mut window_store, LayoutEvent::SpaceExposed(kept, size));
    let _ = engine.handle_event(&mut window_store, LayoutEvent::WindowAdded(kept, window));
    let _ = engine.handle_event(&mut window_store, LayoutEvent::SpaceExposed(gone, size));
    let _ = engine.handle_event(&mut window_store, LayoutEvent::WindowAdded(gone, stray));
    let gone_workspace = engine.virtual_workspace_manager.existing_workspaces(gone)[0].0;
    assert!(engine.workspace_layouts.has_state(gone_workspace));

    engine.forget_space(gone);

    let path = std::env::temp_dir().join(format!(
        "rift-layout-forgotten-desktop-{}-{}.ron",
        std::process::id(),
        window.idx.get()
    ));
    engine
        .save_current_layout(path.clone(), &window_store, Some(kept))
        .expect("a desktop rift forgot must not make the save fail");
    let loaded = LayoutEngine::load(path.clone()).unwrap();
    let _ = std::fs::remove_file(path);

    assert!(
        !loaded.virtual_workspace_manager.workspaces.contains_key(gone_workspace),
        "the forgotten desktop's workspace is left out of the file"
    );
    assert!(loaded.virtual_workspace_manager.initialized_spaces().contains(&kept));
    assert!(
        engine.virtual_workspace_manager.workspaces.contains_key(gone_workspace),
        "saving leaves the live engine's detached workspace where it is"
    );
}

#[cfg(feature = "pending-port")]
/// The remap deletes the workspaces that were on the target desktop to make
/// room for the migrated ones. Their layout state is keyed by the workspace id
/// alone, so nothing drops it by space any more: it was left under an id that
/// no longer resolves, every save from then on failed validation, and the
/// layout was never persisted again — for the whole of an uptime, from the
/// startup remap onwards.
#[test]
fn remap_space_drops_the_layout_state_of_the_workspaces_it_deletes() {
    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let old = SpaceId::new(1071);
    let new = SpaceId::new(3);
    let migrated = WindowId::new(10, 1);
    let displaced = WindowId::new(11, 1);

    for (space, window) in [(old, migrated), (new, displaced)] {
        let _ = engine.handle_event(
            &mut window_store,
            LayoutEvent::SpaceExposed(space, CGSize::new(1453.0, 948.0)),
        );
        let _ = engine.handle_event(&mut window_store, LayoutEvent::WindowAdded(space, window));
    }
    let doomed = engine.virtual_workspace_manager.existing_workspaces(new)[0].0;
    assert!(engine.workspace_layouts.has_state(doomed));

    engine.remap_space(&mut window_store, old, new);

    assert!(
        engine.virtual_workspace_manager.workspace_info(new, doomed).is_none(),
        "the target's own workspace is gone, to make room for the migrated one"
    );
    assert!(
        !engine.workspace_layouts.has_state(doomed),
        "and its layout state went with it, instead of outliving the id"
    );

    let path = std::env::temp_dir().join(format!(
        "rift-remap-orphan-test-{}-{}.ron",
        std::process::id(),
        displaced.idx.get()
    ));
    engine
        .save_current_layout(path.clone(), &window_store, Some(new))
        .expect("a save after a remap still validates");
    let _ = std::fs::remove_file(path);
}

#[cfg(feature = "pending-port")]
/// Restoring a layout has to say more than "put this window in this tree".
/// App rules are re-evaluated on every space activation, so under a catch-all
/// `floating` rule a restored arrangement survives only until the next switch
/// unless the restore also claims the standing a manual toggle has.
#[test]
fn restore_gives_the_saved_tiled_state_the_standing_of_a_manual_choice() {
    let space = SpaceId::new(650);
    let size = CGSize::new(1200.0, 800.0);
    let frame = objc2_core_foundation::CGRect::new(
        objc2_core_foundation::CGPoint::new(10.0, 20.0),
        CGSize::new(700.0, 500.0),
    );
    let saved_tiled = WindowId::new(80, 1);
    let saved_floating = WindowId::new(80, 2);
    // A restart gives a window a new AX identity but leaves its window-server
    // id alone, which is what matches it back to the snapshot.
    let live_tiled = WindowId::new(81, 1);
    let live_floating = WindowId::new(81, 2);

    let mut snapshot = test_engine();
    let mut snapshot_store = WindowStore::default();
    let _ = snapshot.handle_event(&mut snapshot_store, LayoutEvent::SpaceExposed(space, size));
    let snapshot_workspace = snapshot.active_workspace(space).unwrap();
    let snapshot_layout = snapshot.workspace_layouts.active(snapshot_workspace).unwrap();
    snapshot
        .workspace_tree_mut(snapshot_workspace)
        .add_window_after_selection(snapshot_layout, saved_tiled);
    snapshot.floating.add_floating(saved_floating);
    snapshot
        .floating_positions
        .store(space, snapshot_workspace, saved_floating, frame);
    let fingerprint = |window_server_id: u32, title: &str, app_id: &str| WindowFingerprint {
        window_server_id: Some(window_server_id),
        title: Some(title.into()),
        width: 700.0,
        height: 500.0,
        app_id: Some(app_id.into()),
    };
    snapshot
        .persistence
        .windows
        .insert(saved_tiled, fingerprint(8001, "Tiled", "com.example.tiled"));
    snapshot.persistence.windows.insert(
        saved_floating,
        fingerprint(8002, "Floating", "com.example.floating"),
    );
    let path = std::env::temp_dir().join(format!(
        "rift-restore-user-floating-test-{}.ron",
        std::process::id()
    ));
    snapshot.save(path.clone()).unwrap();

    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let _ = engine.handle_event(&mut window_store, LayoutEvent::SpaceExposed(space, size));
    let target_workspace = engine.active_workspace(space).unwrap();
    let live_state = |title: &str, bundle_id: &str, window_server_id: u32| WindowState {
        info: WindowInfo {
            is_standard: true,
            is_root: true,
            is_minimized: false,
            is_resizable: true,
            min_size: None,
            max_size: None,
            title: title.into(),
            frame,
            sys_id: Some(WindowServerId::new(window_server_id)),
            bundle_id: Some(bundle_id.into()),
            path: None,
            ax_role: None,
            ax_subrole: None,
        },
        frame_monotonic: frame,
        is_manageable: true,
        manage_override: None,
    };
    window_store.insert_window(live_tiled, live_state("Tiled", "com.example.tiled", 8001));
    window_store.insert_window(
        live_floating,
        live_state("Floating", "com.example.floating", 8002),
    );
    // Both start floating, the way a catch-all `floating = true` rule leaves
    // every window it has just seen for the first time.
    for window in [live_tiled, live_floating] {
        assert!(engine.virtual_workspace_manager.assign_window_to_workspace(
            &mut window_store,
            space,
            window,
            target_workspace,
        ));
        engine.floating.add_floating(window);
    }
    assert_eq!(window_store.user_floating(live_tiled), None);

    engine
        .restore_layout(
            path.clone(),
            RestoreRequest::new(RestoreScope::Workspace, space),
            &mut window_store,
            &VirtualWorkspaceSettings::default(),
            &LayoutSettings::default(),
        )
        .unwrap();
    let _ = std::fs::remove_file(path);

    assert_eq!(
        window_store.user_floating(live_tiled),
        Some(false),
        "a window the snapshot tiles must outrank the rule that would float it again"
    );
    assert_eq!(
        window_store.user_floating(live_floating),
        Some(true),
        "and one the snapshot floats must keep floating for the same reason"
    );
}

#[cfg(feature = "pending-port")]
/// Schema 2 keyed layout state by `(native space, workspace)`. Such a file
/// must still load — and `floating_positions`, whose keys open with the same
/// two elements before a third, must come through untouched.
#[test]
fn a_schema_2_layout_file_migrates_its_workspace_keys() {
    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let space = SpaceId::new(440);
    let _ = engine.handle_event(
        &mut window_store,
        LayoutEvent::SpaceExposed(space, CGSize::new(2501.0, 1409.0)),
    );
    let workspace = engine.virtual_workspace_manager().active_workspace(space).unwrap();
    let before = engine.workspace_layouts.active(workspace).unwrap();

    // Put the file back into the shape schema 2 wrote.
    let current = engine.serialize_to_string();
    let key = format!("{}", ron::ser::to_string(&workspace).unwrap());
    let old_key = format!("(({}),{})", space.get(), key);
    let marker = "\"workspace_layouts\":(map:{";
    let start = current.find(marker).unwrap() + marker.len();
    let legacy = format!(
        "{}{}{}",
        &current[..start],
        current[start..].replacen(&key, &old_key, 1),
        ""
    )
    .replacen("\"schema_version\":3", "\"schema_version\":2", 1);
    assert!(legacy.contains(&old_key), "the legacy shape was rebuilt");

    let loaded =
        LayoutEngine::deserialize_from_str(&legacy).expect("a schema 2 layout file still loads");
    assert_eq!(
        loaded.workspace_layouts.active(workspace),
        Some(before),
        "the workspace keeps its layout across the key migration"
    );
}

#[cfg(feature = "pending-port")]
/// The age of the snapshot bounds putting the *windows* back, not the
/// desktops. Where a window sat goes stale: after a reboot it has moved on,
/// and reasserting it fights the user. Which layout a desktop is in does not —
/// it is a setting the user chose — and letting it go with the rest is what
/// left a stacked desktop coming back in the default layout after a reboot.
#[test]
fn startup_restore_past_the_window_keeps_the_layout_and_lets_the_windows_go() {
    let space = SpaceId::new(640);
    let size = CGSize::new(1200.0, 800.0);
    let window = WindowId::new(4321, 1);
    let mut snapshot = test_engine();
    let mut snapshot_store = WindowStore::default();
    let _ = snapshot.handle_event(&mut snapshot_store, LayoutEvent::SpaceExposed(space, size));
    let workspace = snapshot.active_workspace(space).unwrap();
    assert!(snapshot.switch_workspace_layout_mode(
        &snapshot_store,
        space,
        workspace,
        LayoutMode::Stack,
    ));
    let _ = snapshot.handle_event(&mut snapshot_store, LayoutEvent::WindowAdded(space, window));
    let path =
        std::env::temp_dir().join(format!("rift-startup-age-test-{}.ron", std::process::id()));
    snapshot.save(path.clone()).unwrap();

    let max_age = std::time::Duration::from_secs(120);
    let fresh = LayoutEngine::load_for_startup_restore(path.clone(), Some(max_age))
        .unwrap()
        .expect("a snapshot written just now is worth restoring");
    assert_eq!(fresh.active_layout_mode_at(space), LayoutMode::Stack);

    let stale = std::time::SystemTime::now() - std::time::Duration::from_secs(600);
    std::fs::File::options()
        .write(true)
        .open(&path)
        .unwrap()
        .set_times(std::fs::FileTimes::new().set_modified(stale))
        .unwrap();

    let restored = LayoutEngine::load_for_startup_restore(path.clone(), Some(max_age))
        .unwrap()
        .expect("a snapshot past the window still describes the desktops");
    assert_eq!(
        restored.active_layout_mode_at(space),
        LayoutMode::Stack,
        "the desktop's layout is a setting, not a snapshot of a moment"
    );
    assert_eq!(
        restored.persistence.pending_len(),
        0,
        "nothing of where the windows were is put back"
    );
    let _ = std::fs::remove_file(path);
}

#[cfg(feature = "pending-port")]
/// A display change can hand the engine a snapshot whose windows have all
/// gone: it matches nothing, and every live window is re-projected instead.
/// The order they go back in is the order they were in — sorting them by
/// WindowId would let an unplug reorder tiles the user arranged, which is
/// what swapped two windows round on every replug.
#[test]
fn a_restore_that_matches_nothing_keeps_the_order_the_windows_were_in() {
    let space = SpaceId::new(131);
    let size = CGSize::new(1200.0, 800.0);
    let frame = objc2_core_foundation::CGRect::new(
        objc2_core_foundation::CGPoint::new(10.0, 20.0),
        CGSize::new(700.0, 500.0),
    );
    let saved = WindowId::new(70, 1);
    // The tree order is the reverse of the WindowId order, so a sort by id
    // is the one thing that cannot be mistaken for having preserved it.
    let first = WindowId::new(96, 1);
    let second = WindowId::new(95, 1);

    let mut snapshot = test_engine();
    let mut snapshot_store = WindowStore::default();
    let _ = snapshot.handle_event(&mut snapshot_store, LayoutEvent::SpaceExposed(space, size));
    let snapshot_workspace = snapshot.active_workspace(space).unwrap();
    let snapshot_layout = snapshot.workspace_layouts.active(snapshot_workspace).unwrap();
    snapshot
        .workspace_tree_mut(snapshot_workspace)
        .add_window_after_selection(snapshot_layout, saved);
    snapshot.persistence.windows.insert(saved, WindowFingerprint {
        window_server_id: Some(7001),
        title: Some("Gone".into()),
        width: 700.0,
        height: 500.0,
        app_id: Some("com.example.gone".into()),
    });
    let path = std::env::temp_dir().join(format!(
        "rift-restore-order-test-{}-{}.ron",
        std::process::id(),
        space.get(),
    ));
    snapshot.save(path.clone()).unwrap();

    let mut engine = test_engine();
    let mut window_store = WindowStore::default();
    let _ = engine.handle_event(&mut window_store, LayoutEvent::SpaceExposed(space, size));
    let target_workspace = engine.active_workspace(space).unwrap();
    let live_state = |title: &str, bundle_id: &str, window_server_id: u32| WindowState {
        info: WindowInfo {
            is_standard: true,
            is_root: true,
            is_minimized: false,
            is_resizable: true,
            min_size: None,
            max_size: None,
            title: title.into(),
            frame,
            sys_id: Some(WindowServerId::new(window_server_id)),
            bundle_id: Some(bundle_id.into()),
            path: None,
            ax_role: None,
            ax_subrole: None,
        },
        frame_monotonic: frame,
        is_manageable: true,
        manage_override: None,
    };
    window_store.insert_window(first, live_state("First", "com.example.first", 9601));
    window_store.insert_window(second, live_state("Second", "com.example.second", 9501));
    for window in [first, second] {
        assert!(engine.virtual_workspace_manager.assign_window_to_workspace(
            &mut window_store,
            space,
            window,
            target_workspace,
        ));
        engine.add_window_to_layout(&mut window_store, space, window);
    }
    assert_eq!(engine.windows_on_space_in_layout_order(space), vec![
        first, second
    ]);

    let report = engine
        .restore_layout(
            path.clone(),
            RestoreRequest::new(RestoreScope::Workspace, space),
            &mut window_store,
            &VirtualWorkspaceSettings::default(),
            &LayoutSettings::default(),
        )
        .unwrap();
    let _ = std::fs::remove_file(path);

    assert_eq!(report.matched, 0, "the snapshot's window is gone");
    assert_eq!(
        engine.windows_on_space_in_layout_order(space),
        vec![first, second],
        "the live windows keep the order they were in"
    );
}
