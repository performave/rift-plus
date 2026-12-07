use objc2_core_foundation::{CGPoint, CGRect, CGSize};

use super::matcher::MatchScope;
use super::snapshot::CURRENT_SCHEMA_VERSION;
use super::*;
use crate::actor::app::WindowInfo;
use crate::common::config::{AppWorkspaceRule, LayoutMode};
use crate::layout_engine::systems::WindowQuery;
use crate::layout_engine::{LayoutEvent, LayoutSystemKind};
use crate::model::virtual_workspace::WorkspaceTransferReason;
use crate::model::{AppRuleResult, VirtualWorkspace, WindowRuleContext};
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
    engine.resolve_saved_spaces(store, &current, current.len(), &inventory, &HashMap::default());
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
    let version = format!("\"schema_version\":{CURRENT_SCHEMA_VERSION}");
    LayoutEngine::deserialize_from_str(&empty.replacen(&format!("{version},"), "", 1)).unwrap();
    assert_rejected(
        &empty.replacen(
            &version,
            &format!("\"schema_version\":{}", CURRENT_SCHEMA_VERSION + 1),
            1,
        ),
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
        good.replacen(
            &format!("\"schema_version\":{CURRENT_SCHEMA_VERSION}"),
            "\"schema_version\":99",
            1,
        ),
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

fn window_state(title: &str, app_id: &str, window_server_id: u32, frame: CGRect) -> WindowState {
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
            title: title.into(),
            frame,
            sys_id: Some(WindowServerId::new(window_server_id)),
            bundle_id: Some(app_id.into()),
            path: None,
            ax_role: None,
            ax_subrole: None,
        },
        frame_monotonic: frame,
        is_manageable: true,
        manage_override: None,
    }
}

/// What `save_current_layout` writes for this engine: the file a restart or a restore reads.
fn saved(engine: &LayoutEngine, store: &WindowStore, active_space: Option<SpaceId>) -> String {
    let path = std::env::temp_dir().join(format!(
        "rift-persistence-save-{}-{}.ron",
        std::process::id(),
        SAVE_TEMP_COUNTER.fetch_add(1, AtomicOrdering::Relaxed),
    ));
    engine
        .save_current_layout(path.clone(), store, active_space)
        .expect("the layout saves");
    let file = fs::read_to_string(&path).unwrap();
    let _ = fs::remove_file(path);
    file
}

/// The saved window whose fingerprint has `title`, and the workspace it goes back to.
fn saved_window(engine: &LayoutEngine, title: &str) -> (WindowId, VirtualWorkspaceId) {
    let mut found = (engine.persistence.pending.iter())
        .filter(|(_, saved)| saved.fingerprint.title.as_deref() == Some(title))
        .map(|(window, saved)| (*window, saved.workspace));
    let only = found.next().unwrap_or_else(|| panic!("no saved window is titled {title:?}"));
    assert!(
        found.next().is_none(),
        "more than one saved window is titled {title:?}"
    );
    only
}

/// The titles of the windows in a workspace's active tree, in tree order.
fn titles_in_tree(engine: &LayoutEngine, id: VirtualWorkspaceId) -> Vec<String> {
    let workspace = &engine.workspaces[id];
    let layout = workspace.active_layout().expect("the workspace has a tree");
    (workspace.layout_system.windows(layout, WindowQuery::All).into_iter())
        .map(|window| {
            let saved = engine.persistence.pending.get(&window);
            let title = saved.and_then(|saved| saved.fingerprint.title.clone());
            title.unwrap_or_else(|| format!("{window:?}"))
        })
        .collect()
}

fn frame(x: f64, y: f64, width: f64, height: f64) -> CGRect {
    CGRect::new(CGPoint::new(x, y), CGSize::new(width, height))
}

/// The state every upstream and merged fixture holds: three desktops on three displays, one each
/// in bsp, stack and traditional, and a float on the first. Upstream v0.7.0 and v0.8.6 wrote
/// `fixtures/upstream-schema-{3,5}.ron` from this same state, built through their own APIs.
fn composite() -> (LayoutEngine, WindowStore) {
    let settings = VirtualWorkspaceSettings::default();
    let mut engine = LayoutEngine::new(&settings, &LayoutSettings::default());
    let mut store = WindowStore::default();
    let (a, b, c) = (SpaceId::new(901), SpaceId::new(902), SpaceId::new(903));
    engine.workspaces.ensure_visible_spaces(&[a, b, c], 3, |_| None);
    for (space, display, width, height) in [
        (a, "UUID-A", 1440.0, 900.0),
        (b, "UUID-B", 1920.0, 1080.0),
        (c, "UUID-C", 1280.0, 800.0),
    ] {
        let size = CGSize::new(width, height);
        let _ = engine.handle_event(&mut store, LayoutEvent::SpaceExposed(space, size));
        engine.update_space_display(space, Some(display));
    }
    let (wa, wb, wc) = (ws(&engine, a, 0), ws(&engine, b, 0), ws(&engine, c, 0));
    for (space, workspace, mode) in [
        (a, wa, LayoutMode::Bsp),
        (b, wb, LayoutMode::Stack),
        (c, wc, LayoutMode::Traditional),
    ] {
        let _ = engine.switch_workspace_layout_mode(&store, space, workspace, mode);
    }
    for (window, title, app_id, server_id, space, workspace) in [
        (win(501, 1), "Notes", "com.example.notes", 5011, a, wa),
        (win(501, 2), "Draft", "com.example.notes", 5012, a, wa),
        (win(502, 1), "Terminal", "com.example.term", 5021, a, wa),
        (win(504, 1), "Mail", "com.example.mail", 5041, b, wb),
        (win(504, 2), "Inbox", "com.example.mail", 5042, b, wb),
        (win(505, 1), "Browser", "com.example.web", 5051, c, wc),
        (win(505, 2), "Docs", "com.example.web", 5052, c, wc),
    ] {
        store.insert_window(
            window,
            window_state(title, app_id, server_id, frame(0.0, 0.0, 700.0, 500.0)),
        );
        assert!(
            engine
                .workspaces
                .assign_window_to_workspace(&mut store, space, window, workspace)
        );
        engine.add_window_to_layout(&mut store, space, window);
    }
    let float = win(503, 1);
    store.insert_window(
        float,
        window_state(
            "Calculator",
            "com.example.calc",
            5031,
            frame(100.0, 120.0, 640.0, 480.0),
        ),
    );
    assert!(engine.workspaces.assign_window_to_workspace(&mut store, a, float, wa));
    engine.floating.add_floating(float);
    (engine, store)
}

// The schemas a layout file has had, one fixture each, as the build that wrote it wrote it:
//
// - `fork-schema-2.ron`: the fork's schema 2, which is the merge base's and so upstream's own. The
//   persistence-restart harness derived it from `fork-schema-3.ron` by putting the native Space
//   back into the `workspace_layouts` keys, the inverse of the fork's 2-to-3 migration.
// - `fork-schema-3.ron`: the fork's schema 3, saved by 0.5.10-plus.9 in the test VM (TextEdit
//   documents in bsp and stack, floats, a desktop with a tree for two display sizes).
// - `fork-schema-3-developer.ron`: the layout header of `tests/traces/display_churn_clamshell.trace`,
//   the developer's own running engine, with the window titles replaced. Workspaces there keep a
//   tree for up to four display sizes.
// - `upstream-schema-3.ron`, `upstream-schema-5.ron`: written by upstream v0.7.0 and v0.8.6 from
//   the state `composite()` builds. No upstream release wrote 4: v0.6.3 to v0.7.0 wrote 3 and
//   v0.7.1 on writes 5, the jump coming in one commit (`e963b612`). The loader reads a 4 as a 5,
//   which `upstream_schemas_3_to_5_load_with_every_desktop_and_float` checks on the 5 renumbered.
// - `schema-6.ron`: written by this build from the same state. It is byte for byte upstream's
//   schema 5 apart from the number.
const FORK_SCHEMA_2: &str = include_str!("fixtures/fork-schema-2.ron");
const FORK_SCHEMA_3: &str = include_str!("fixtures/fork-schema-3.ron");
const FORK_SCHEMA_3_DEVELOPER: &str = include_str!("fixtures/fork-schema-3-developer.ron");
const UPSTREAM_SCHEMA_3: &str = include_str!("fixtures/upstream-schema-3.ron");
const UPSTREAM_SCHEMA_5: &str = include_str!("fixtures/upstream-schema-5.ron");
const SCHEMA_6: &str = include_str!("fixtures/schema-6.ron");

/// A slotmap key as a layout file writes it, `(idx:3,version:5)`.
fn key<T: serde::de::DeserializeOwned>(ron: &str) -> T { ron::from_str(ron).unwrap() }

/// What the VM's fork files hold, wherever a loader puts it.
fn assert_the_vm_composite(engine: &LayoutEngine) {
    let (_, bsp) = saved_window(engine, "prs-1.txt");
    assert_eq!(engine.workspaces[bsp].layout_mode(), LayoutMode::Bsp);
    assert_eq!(titles_in_tree(engine, bsp), [
        "prs-1.txt",
        "prs-2.txt",
        "prs-3.txt",
        "prs-4.txt"
    ]);
    let (_, stack) = saved_window(engine, "prs-6.txt");
    assert_eq!(engine.workspaces[stack].layout_mode(), LayoutMode::Stack);
    assert_eq!(titles_in_tree(engine, stack), [
        "prs-6.txt",
        "prs-7.txt",
        "prs-8.txt"
    ]);
    let (float, home) = saved_window(engine, "prs-5.txt");
    assert_eq!(home, bsp);
    assert_eq!(
        engine.persistence.pending[&float].frame,
        Some(frame(392.0, 229.0, 673.0, 439.0)),
        "a remembered float keeps its frame"
    );
}

/// What `composite()` holds, wherever a loader puts it.
fn assert_the_composite(engine: &LayoutEngine) {
    for (first, mode, titles) in [
        ("Notes", LayoutMode::Bsp, &["Notes", "Draft", "Terminal"][..]),
        ("Mail", LayoutMode::Stack, &["Mail", "Inbox"][..]),
        ("Browser", LayoutMode::Traditional, &["Browser", "Docs"][..]),
    ] {
        let (_, workspace) = saved_window(engine, first);
        assert_eq!(
            engine.workspaces[workspace].layout_mode(),
            mode,
            "{first}'s desktop"
        );
        assert_eq!(titles_in_tree(engine, workspace), titles, "{first}'s desktop");
    }
    let (float, home) = saved_window(engine, "Calculator");
    assert_eq!(home, saved_window(engine, "Notes").1);
    assert_eq!(
        engine.persistence.pending[&float].frame,
        Some(frame(100.0, 120.0, 640.0, 480.0))
    );
    assert_eq!(engine.workspaces.workspaces.len(), 12);
}

/// The fork's schema 3 and upstream's schema 3 are different formats under one number, and every
/// fork user's `layout.ron` is the fork's. Read as upstream's, it failed to parse, startup fell
/// back to a fresh layout, and the first autosave overwrote it.
#[test]
fn the_forks_schema_3_is_told_from_upstreams_by_shape() {
    let engine = LayoutEngine::deserialize_from_str(FORK_SCHEMA_3).unwrap();
    assert_the_vm_composite(&engine);

    // This desktop had a tree for two display sizes. The one for the size it was last shown at
    // is the one kept, and the other goes the first time it is shown (decision 16).
    let mut engine = engine;
    let (_, docs) = saved_window(&engine, "doc1.txt");
    assert_eq!(
        engine.workspaces[docs].layout_state.active(),
        Some(key("(idx:2,version:1)"))
    );
    assert_eq!(engine.workspaces[docs].layout_state.all_layouts().count(), 2);
    engine.workspaces[docs].ensure_layout_for_size(CGSize::new(2147.0, 1137.0));
    assert_eq!(engine.workspaces[docs].layout_state.all_layouts().count(), 1);
    assert_eq!(titles_in_tree(&engine, docs), [
        "doc3.txt", "doc1.txt", "doc2.txt", "Untitled"
    ]);

    // Saved again, the file is the merged format, with no layout state beside the workspaces.
    let file = engine.serialize_to_string(&WindowStore::default());
    assert!(file.contains(&format!("\"schema_version\":{CURRENT_SCHEMA_VERSION}")));
    assert!(!file.contains("\"workspace_layouts\":"));
    assert_the_vm_composite(&LayoutEngine::deserialize_from_str(&file).unwrap());

    // Keyed by workspace is the fork's 3 and nothing else's: under any other number it is damage,
    // and guessing it is the fork's would read whatever the damage left.
    for version in [2, 4, CURRENT_SCHEMA_VERSION] {
        assert_rejected(
            &FORK_SCHEMA_3.replacen(
                "\"schema_version\":3",
                &format!("\"schema_version\":{version}"),
                1,
            ),
            "layout state keyed by workspace is the fork's schema 3",
        );
    }
    let orphan = FORK_SCHEMA_3.replacen(
        "(idx:9,version:1):(configurations:",
        "(idx:99,version:1):(configurations:",
        1,
    );
    assert_rejected(&orphan, "layout state references missing workspace");
}

/// The developer's own file keeps a tree for up to four display sizes per desktop. Each folds
/// into the one tree the merged engine keeps per workspace (decision 16), and the one it keeps is
/// the tree for the size the desktop was last shown at.
#[test]
fn the_developers_fork_file_keeps_each_desktops_tree_for_the_size_last_shown() {
    let engine = LayoutEngine::deserialize_snapshot_from_str(FORK_SCHEMA_3_DEVELOPER).unwrap();
    for (workspace, kept, sizes) in [
        ("(idx:3,version:5)", "(idx:2,version:1)", 4),
        ("(idx:13,version:11)", "(idx:4,version:1)", 4),
        ("(idx:17,version:1)", "(idx:3,version:1)", 3),
        ("(idx:4,version:9)", "(idx:2,version:1)", 2),
    ] {
        let workspace: VirtualWorkspaceId = key(workspace);
        let state = &engine.workspaces[workspace].layout_state;
        assert_eq!(state.active(), Some(key(kept)), "{workspace:?}");
        assert_eq!(state.all_layouts().count(), sizes, "{workspace:?}");
    }
    let tiled: VirtualWorkspaceId = key("(idx:17,version:1)");
    assert_eq!(titles_in_tree(&engine, tiled), ["Window 5", "Window 12"]);
    assert_eq!(
        engine.workspaces[tiled].layout_state.active_size(),
        Some(CGSize::new(2501.0, 1409.0))
    );

    // A desktop with no tree for the size it was last shown at (the fork's own loader refused
    // that, so only damage makes one) keeps its largest size's tree, here 2560 by 1409.
    let entry = FORK_SCHEMA_3_DEVELOPER.find("(idx:3,version:5):(configurations:").unwrap();
    let at = entry
        + FORK_SCHEMA_3_DEVELOPER[entry..]
            .find("active_size:(width:2501,height:1409)")
            .unwrap();
    let mut damaged = FORK_SCHEMA_3_DEVELOPER.to_owned();
    damaged.replace_range(
        at..at + "active_size:(width:2501,height:1409)".len(),
        "active_size:(width:800,height:600)",
    );
    let engine = LayoutEngine::deserialize_from_str(&damaged).unwrap();
    let state = &engine.workspaces[key::<VirtualWorkspaceId>("(idx:3,version:5)")].layout_state;
    assert_eq!(state.active(), Some(key("(idx:4,version:1)")));
    assert_eq!(state.active_size(), Some(CGSize::new(2560.0, 1409.0)));

    // And one with no sizes at all keeps the tree it last used.
    let lone = "(idx:9,version:1):(configurations:{(width:1864,height:1049):(idx:1,version:1)}";
    assert!(FORK_SCHEMA_3.contains(lone));
    let sizeless = FORK_SCHEMA_3.replacen(lone, "(idx:9,version:1):(configurations:{}", 1);
    assert_the_vm_composite(&LayoutEngine::deserialize_from_str(&sizeless).unwrap());
}

/// Upstream's own files load: its schema 3 (v0.6.3 to v0.7.0), its 5 (v0.7.1 on), and a 4, which
/// no release wrote and which reads as a 5.
#[test]
fn upstream_schemas_3_to_5_load_with_every_desktop_and_float() {
    let four = UPSTREAM_SCHEMA_5.replacen("\"schema_version\":5", "\"schema_version\":4", 1);
    for (name, file) in [
        ("3", UPSTREAM_SCHEMA_3),
        ("4", four.as_str()),
        ("5", UPSTREAM_SCHEMA_5),
    ] {
        let engine = LayoutEngine::deserialize_from_str(file)
            .unwrap_or_else(|error| panic!("upstream's schema {name}: {error:#}"));
        assert_the_composite(&engine);
    }
}

/// Schema 6 is what this build writes and what the next one must read. The committed file is
/// today's, and what the build writes now loads the same way.
#[test]
fn schema_6_is_what_this_build_writes_and_reads() {
    assert_the_composite(&LayoutEngine::deserialize_from_str(SCHEMA_6).unwrap());
    let (engine, store) = composite();
    let file = saved(&engine, &store, Some(SpaceId::new(901)));
    assert!(file.starts_with(&format!("{{\"schema_version\":{CURRENT_SCHEMA_VERSION},")));
    assert!(
        !file.contains("\"display_archive\":"),
        "an engine the reactor gave no archive writes none"
    );
    assert_the_composite(&LayoutEngine::deserialize_from_str(&file).unwrap());
    // A fork build reads at most 3 and refuses this file as too new rather than misreading it,
    // which is why the merged format took a number of its own.
    assert_rejected(
        &file.replacen(
            &format!("\"schema_version\":{CURRENT_SCHEMA_VERSION}"),
            "\"schema_version\":7",
            1,
        ),
        "newer than supported version 6",
    );
}

/// Schema 6 has a place for the display archive, so saving it needed no schema 7. A file whose
/// archive this build cannot read -- here one in a shape it never wrote -- loads, the rest of it
/// intact, and the next save leaves the archive out rather than vouching for a record it could
/// not take up.
#[test]
fn a_file_carrying_a_display_archive_loads_and_the_next_save_leaves_it_out() {
    let archive = r#""display_archive":Some([(display:"UUID-B",desktops:[(902)],given_up:true,trees:{(idx:5,version:1):"stack"})]),"#;
    let file = SCHEMA_6.replacen(
        "\"persisted_windows\":",
        &format!("{archive}\"persisted_windows\":"),
        1,
    );
    assert!(file.contains("\"display_archive\":Some("));
    let engine = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert_the_composite(&engine);
    assert!(!engine.serialize_to_string(&WindowStore::default()).contains("display_archive"));
}

/// The display record's saved form goes into the file and comes back out of it unchanged, which
/// is what lets a restart of rift while a display is away keep that display's return (DC-01,
/// DC-18); the reactor's half is `display_archive::a_restart_while_a_display_is_away_keeps_its_return`.
#[test]
fn a_saved_display_archive_comes_back_from_the_file() {
    use crate::model::display_archive::{
        SavedDepartureSnapshot, SavedDisplayArchive, SavedDisplayRecord, SavedRecordedDisplay,
    };
    let (mut engine, store) = composite();
    let archive = SavedDisplayArchive {
        record: Some(SavedDisplayRecord {
            layout: "a layout".into(),
            windows: vec![(WindowId::new(1, 101), SpaceId::new(902))],
            members: vec![(SpaceId::new(902), vec![WindowId::new(1, 101)])],
            displays: vec![SavedRecordedDisplay {
                uuid: "UUID-B".into(),
                desktops: vec![SpaceId::new(902)],
                shown: Some(SpaceId::new(902)),
            }],
            survivor: "UUID-A".into(),
            stopgaps: vec![(SpaceId::new(950), SpaceId::new(902))],
            ..SavedDisplayRecord::default()
        }),
        last_departure: Some(SavedDepartureSnapshot {
            layout: "the last departure".into(),
            then: vec![(SpaceId::new(903), SpaceId::new(902))],
        }),
        ..SavedDisplayArchive::default()
    };
    engine.set_display_archive(Some(archive.clone()));
    let file = saved(&engine, &store, Some(SpaceId::new(901)));
    assert!(file.contains("\"display_archive\":Some("));
    let mut read = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert_the_composite(&read);
    assert_eq!(read.take_display_archive(), Some(archive));
}

/// Every recorded trace starts with a layout snapshot of the engine that recorded it, in whatever
/// schema that build wrote: the fork's 2 in the five older fixtures, its 3 in the rest. The
/// replay reads it through `deserialize_snapshot_from_str`, so a schema it cannot read fails the
/// whole trace at its header (trace-golden's `load-failed: header: layout`).
#[test]
fn every_recorded_traces_layout_header_loads() {
    let mut loaded = Vec::new();
    for dir in ["tests/traces", "harness/trace-golden/traces"] {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join(dir);
        let mut traces: Vec<_> = (fs::read_dir(&root).unwrap())
            .map(|entry| entry.unwrap().path())
            .filter(|path| path.extension().is_some_and(|extension| extension == "trace"))
            .collect();
        traces.sort();
        for trace in traces {
            let text = fs::read_to_string(&trace).unwrap();
            let header = text.lines().nth(1).expect("a trace has a layout line");
            if let Err(error) = LayoutEngine::deserialize_snapshot_from_str(header) {
                panic!("{}: {error:#}", trace.display());
            }
            loaded.push(trace);
        }
    }
    // Both corpora, 7 and 12 traces, so that this cannot pass by finding nothing.
    assert!(loaded.len() >= 19, "found only {} traces", loaded.len());
}

/// A desktop rift has listed workspaces for but never shown has no layout tree. The fork's loader
/// rejected a file containing one and the save validated the live engine against the loader's
/// rules, so on any machine with a spare desktop every heartbeat and shutdown save failed and
/// nothing was ever there to restore (PE-02). The fork pruned such desktops from the file; the
/// merged format keeps them, without a tree, as upstream does since `fd9ec80e`, which meets the
/// same guarantee: the save succeeds and the file loads. The name is the fork's.
#[test]
fn save_prunes_desktops_never_shown_and_the_file_loads() {
    let settings = VirtualWorkspaceSettings::default();
    let (shown, spare) = (SpaceId::new(31), SpaceId::new(57));
    let (mut engine, mut store) = fresh(&settings, &[(shown, "display")]);
    let window = win(42, 8);
    let home = ws(&engine, shown, 0);
    open(&mut engine, &mut store, home, window);
    // Listing is what a space query or a workspace switch on another display does; it creates the
    // workspaces without laying the desktop out.
    engine.workspaces.ensure_space_initialized(spare);
    let spare_workspace = ws(&engine, spare, 0);
    assert!(engine.workspaces[spare_workspace].active_layout().is_none());

    let file = saved(&engine, &store, Some(shown));
    let loaded = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert_eq!(loaded.persistence.pending[&window].workspace, home);
    assert_eq!(
        loaded.workspaces.workspace_ids(spare),
        engine.workspaces.workspace_ids(spare),
        "the desktop never shown keeps its workspaces in the file"
    );
    assert!(loaded.workspaces[spare_workspace].active_layout().is_none());
}

/// The display record forgets a desktop by taking it out of the index and keeping its workspaces
/// in the slotmap, because a stale key held anywhere else panics. The save rejected exactly that
/// state ("workspace ... is not indexed"), so the first desktop rift destroyed after a return, a
/// stand-in or one macOS minted for the return, stopped every save for the rest of the uptime.
/// Found in the VM: autosave failing once a minute from the moment rift retired desktop 174.
#[test]
fn a_forgotten_desktop_does_not_stop_the_layout_being_saved() {
    let settings = VirtualWorkspaceSettings::default();
    let (kept, gone) = (SpaceId::new(31), SpaceId::new(174));
    let (mut engine, mut store) = fresh(&settings, &[(kept, "a"), (gone, "b")]);
    let (window, stray) = (win(42, 8), win(42, 9));
    let home = ws(&engine, kept, 0);
    open(&mut engine, &mut store, home, window);
    let gone_workspace = ws(&engine, gone, 0);
    open(&mut engine, &mut store, gone_workspace, stray);
    // What forgetting the desktop leaves until the display record's own forget is ported: the
    // desktop is out of the index and its workspaces are still in the slotmap.
    engine.workspaces.active_workspace_per_space.remove(&gone);
    assert!(engine.workspaces.unindexed_workspaces().contains(&gone_workspace));

    let file = saved(&engine, &store, Some(kept));
    let loaded = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert!(
        !loaded.workspaces.workspaces.contains_key(gone_workspace),
        "the forgotten desktop's workspace is left out of the file"
    );
    assert!(loaded.persistence.pending.contains_key(&window));
    assert!(
        !loaded.persistence.pending.contains_key(&stray),
        "and so is its window"
    );
    assert!(loaded.workspaces.layout_spaces().contains(&kept));
    assert!(
        engine.workspaces.workspaces.contains_key(gone_workspace),
        "saving leaves the live engine's detached workspace where it is"
    );
}

/// The remap deletes the workspaces that were on the target desktop to make room for the
/// migrated ones. Their layout state outlived them under the fork's side index, every save from
/// then on failed validation, and the layout was never persisted again (PE-03). In the merged
/// format the layout state lives in the workspace and goes with it; what is left to pin is that
/// nothing keyed by a deleted workspace survives it and the next save still validates.
#[test]
fn remap_space_drops_the_layout_state_of_the_workspaces_it_deletes() {
    let settings = VirtualWorkspaceSettings::default();
    let (old, new) = (SpaceId::new(1071), SpaceId::new(3));
    let (mut engine, mut store) = fresh(&settings, &[(old, "a"), (new, "b")]);
    let (migrated, displaced) = (win(10, 1), win(11, 1));
    let home = ws(&engine, old, 0);
    open(&mut engine, &mut store, home, migrated);
    let doomed = ws(&engine, new, 0);
    open(&mut engine, &mut store, doomed, displaced);
    let float = win(12, 1);
    store.insert_window(float, live_state(float));
    assert!(engine.workspaces.assign_window_to_workspace(&mut store, new, float, doomed));
    engine.floating.add_floating(float);
    engine.floating_positions.store(doomed, float, frame(10.0, 10.0, 300.0, 200.0));

    engine.remap_space(&mut store, old, new);

    assert!(
        !engine.workspaces.workspaces.contains_key(doomed),
        "the target's own workspace is gone, to make room for the migrated one"
    );
    assert!(
        engine.floating_positions.get(doomed, float).is_none(),
        "and nothing keyed by it is left"
    );
    let file = saved(&engine, &store, Some(new));
    LayoutEngine::deserialize_from_str(&file).expect("a save after a remap still validates");
}

/// Restoring a layout has to say more than "put this window in this tree". App rules run again at
/// every space activation, so under a catch-all `floating` rule a restored arrangement survives
/// only until the next switch, unless the restore also gives it the standing a manual toggle has
/// (PE-01, WL-05).
#[test]
fn restore_gives_the_saved_tiled_state_the_standing_of_a_manual_choice() {
    let space = SpaceId::new(650);
    let bounds = frame(10.0, 20.0, 700.0, 500.0);
    let (saved_tiled, saved_floating) = (win(80, 1), win(80, 2));
    // A restart gives a window a new AX identity but leaves its window-server id alone, which is
    // what matches it back to the snapshot.
    let (live_tiled, live_floating) = (win(81, 1), win(81, 2));
    let tiled = |window| (window, window_state("Tiled", "com.example.tiled", 8001, bounds));
    let floating = |window| {
        (
            window,
            window_state("Floating", "com.example.floating", 8002, bounds),
        )
    };

    let (mut snapshot, mut snapshot_store) =
        fresh(&VirtualWorkspaceSettings::default(), &[(space, "display")]);
    let saved_workspace = ws(&snapshot, space, 0);
    for (window, state) in [tiled(saved_tiled), floating(saved_floating)] {
        snapshot_store.insert_window(window, state);
        assert!(snapshot.workspaces.assign_window_to_workspace(
            &mut snapshot_store,
            space,
            window,
            saved_workspace
        ));
    }
    snapshot.add_window_to_layout(&mut snapshot_store, space, saved_tiled);
    snapshot.floating.add_floating(saved_floating);
    let file = saved(&snapshot, &snapshot_store, Some(space));

    // The rule a float-by-default config has: every window floats unless the user says otherwise.
    let float_by_default = VirtualWorkspaceSettings {
        app_rules: vec![AppWorkspaceRule {
            title_regex: Some(".*".into()),
            floating: true,
            ..Default::default()
        }],
        ..Default::default()
    };
    let (mut engine, mut store) = fresh(&float_by_default, &[(space, "display")]);
    let target = ws(&engine, space, 0);
    // Both start floating, the way the rule leaves every window it has just seen.
    for (window, state) in [tiled(live_tiled), floating(live_floating)] {
        store.insert_window(window, state);
        assert!(engine.workspaces.assign_window_to_workspace(&mut store, space, window, target));
        engine.floating.add_floating(window);
    }
    assert_eq!(store.user_floating(live_tiled), None);

    let report = restore(
        &mut engine,
        &mut store,
        &file,
        RestoreScope::Workspace,
        space,
        RestoreSource::SavedActiveSpace,
    )
    .unwrap();
    assert_eq!(report.matched, 2);
    assert_eq!(
        store.user_floating(live_tiled),
        Some(false),
        "a window the snapshot tiles must outrank the rule that would float it again"
    );
    assert_eq!(
        store.user_floating(live_floating),
        Some(true),
        "and one the snapshot floats must keep floating for the same reason"
    );

    // What the next space activation does: run the rules again. The catch-all would float the
    // window; the restored verdict keeps it tiled.
    let rules = WindowRuleContext {
        app_bundle_id: Some("com.example.tiled"),
        ..Default::default()
    };
    match engine.assign_window_with_app_info(&mut store, live_tiled, space, rules, false) {
        Ok(Some(AppRuleResult::Managed(effects))) => assert!(!effects.floating),
        other => panic!("the restored window stays managed: {other:?}"),
    }
}

/// Schema 2 keyed layout state by native Space and workspace. Such a file must still load, and
/// `floating_positions`, whose keys open with the same two elements before a third, must come
/// through with it (PE-08). The fork read it by rewriting the keys as text, which is where the
/// float positions were at risk; upstream reads the pair keys as they are. The file is the VM's
/// composite in the shape schema 2 had.
#[test]
fn a_schema_2_layout_file_migrates_its_workspace_keys() {
    assert!(FORK_SCHEMA_2.contains("\"schema_version\":2"));
    assert!(FORK_SCHEMA_2.contains("\"workspace_layouts\":(map:{((19),(idx:9,version:1)):"));
    let engine =
        LayoutEngine::deserialize_from_str(FORK_SCHEMA_2).expect("a schema 2 file still loads");
    assert_the_vm_composite(&engine);
    let start_pages: Vec<_> = (engine.persistence.pending.values())
        .filter(|saved| saved.fingerprint.title.as_deref() == Some("Start Page"))
        .map(|saved| saved.frame)
        .collect();
    assert_eq!(start_pages, [Some(frame(-1854.0, 36.0, 1854.0, 1039.0)); 2]);
}

/// The age of the snapshot bounds putting the *windows* back, not the desktops. Where a window
/// sat goes stale: after a reboot it has moved on, and reasserting it fights the user. Which
/// layout a desktop is in does not, being a setting the user chose, and letting it go with the
/// rest is what left a stacked desktop coming back in the default layout after a reboot (PE-05).
#[test]
fn startup_restore_past_the_window_keeps_the_layout_and_lets_the_windows_go() {
    let space = SpaceId::new(640);
    let (mut snapshot, mut store) =
        fresh(&VirtualWorkspaceSettings::default(), &[(space, "display")]);
    let workspace = ws(&snapshot, space, 0);
    assert!(snapshot.switch_workspace_layout_mode(&store, space, workspace, LayoutMode::Stack));
    let window = win(4321, 1);
    open(&mut snapshot, &mut store, workspace, window);
    let path =
        std::env::temp_dir().join(format!("rift-startup-age-test-{}.ron", std::process::id()));
    fs::write(&path, saved(&snapshot, &store, Some(space))).unwrap();

    let max_age = Duration::from_secs(120);
    let young = LayoutEngine::load_for_startup_restore(path.clone(), Some(max_age)).unwrap();
    assert_eq!(young.workspaces[workspace].layout_mode(), LayoutMode::Stack);

    let long_ago = SystemTime::now() - Duration::from_secs(600);
    (File::options().write(true).open(&path).unwrap())
        .set_times(fs::FileTimes::new().set_modified(long_ago))
        .unwrap();
    let restored = LayoutEngine::load_for_startup_restore(path.clone(), Some(max_age)).unwrap();
    let file = fs::read_to_string(&path).unwrap();
    let _ = fs::remove_file(path);
    assert_eq!(
        restored.workspaces[workspace].layout_mode(),
        LayoutMode::Stack,
        "the desktop's layout is a setting, not a snapshot of a moment"
    );
    assert!(
        restored.persistence.pending.is_empty(),
        "nothing of where the windows were is put back"
    );
    assert!(
        tree(&restored, workspace).is_empty(),
        "not even the slot the window had"
    );

    // Which windows go turns on the age alone. With the window and its app both still there, as a
    // test cannot arrange through the live checks, a young file keeps the window and a stale one
    // lets it go.
    for (stale, kept) in [(false, true), (true, false)] {
        let mut engine = LayoutEngine::deserialize_from_str(&file).unwrap();
        engine.await_topology();
        engine.discard_startup_candidates(stale, |_, _| true, |_| true);
        assert_eq!(
            engine.persistence.pending.contains_key(&window),
            kept,
            "stale: {stale}"
        );
        assert_eq!(
            tree(&engine, workspace).contains(&window),
            kept,
            "stale: {stale}"
        );
        assert_eq!(engine.workspaces[workspace].layout_mode(), LayoutMode::Stack);
    }
}

/// A display change can hand the engine a snapshot whose windows have all gone: it matches
/// nothing, and every live window is put back instead. The order they go back in is the order
/// they were in; sorting them by WindowId let an unplug reorder tiles the user arranged, which is
/// what swapped two windows round on every replug (PE-06).
#[test]
fn a_restore_that_matches_nothing_keeps_the_order_the_windows_were_in() {
    let space = SpaceId::new(131);
    let settings = VirtualWorkspaceSettings::default();
    let (mut snapshot, mut snapshot_store) = fresh(&settings, &[(space, "display")]);
    let gone = win(70, 1);
    snapshot_store.insert_window(
        gone,
        window_state("Gone", "com.example.gone", 7001, frame(10.0, 20.0, 700.0, 500.0)),
    );
    let saved_workspace = ws(&snapshot, space, 0);
    assert!(snapshot.workspaces.assign_window_to_workspace(
        &mut snapshot_store,
        space,
        gone,
        saved_workspace
    ));
    snapshot.add_window_to_layout(&mut snapshot_store, space, gone);
    let file = saved(&snapshot, &snapshot_store, Some(space));

    // The tree order is the reverse of the WindowId order, so a sort by id is the one thing that
    // cannot be mistaken for having kept it.
    let (first, second) = (win(96, 1), win(95, 1));
    let (mut engine, mut store) = fresh(&settings, &[(space, "display")]);
    let target = ws(&engine, space, 0);
    open(&mut engine, &mut store, target, first);
    open(&mut engine, &mut store, target, second);
    assert_eq!(tree(&engine, target), [first, second]);

    let report = restore(
        &mut engine,
        &mut store,
        &file,
        RestoreScope::Workspace,
        space,
        RestoreSource::SavedActiveSpace,
    )
    .unwrap();
    assert_eq!(report.matched, 0, "the snapshot's window is gone");
    assert_eq!(
        tree(&engine, target),
        [first, second],
        "the live windows keep the order they were in"
    );
}

/// hotkeys-input's `restore_layout`: a tree saved, mirrored, then restored
/// from the file is the tree that was saved, window for window. Its one miss
/// in the guest was a window the restore no longer knew by its size, not the
/// restore (a size clamped by a cross-display move; `regrow_after_move`).
#[test]
fn a_restore_after_a_mirror_brings_the_saved_tree_back() {
    let settings = VirtualWorkspaceSettings::default();
    let space = SpaceId::new(636);
    let (mut engine, mut store) = fresh(&settings, &[(space, "display-a")]);
    let id = ws(&engine, space, 0);
    let _ = engine.switch_workspace_layout_mode(&store, space, id, LayoutMode::Bsp);
    for window in [win(9, 1), win(9, 2), win(9, 3)] {
        open(&mut engine, &mut store, id, window);
    }
    let before = tree(&engine, id);
    let file = saved(&engine, &store, Some(space));
    let _ = engine.handle_command(
        &mut store,
        Some(space),
        &[space],
        &HashMap::default(),
        crate::layout_engine::LayoutCommand::Mirror(rift_protocol::MirrorAxis::Y),
    );
    assert_ne!(
        tree(&engine, id),
        before,
        "the mirror changed nothing to restore"
    );
    let report = restore(
        &mut engine,
        &mut store,
        &file,
        RestoreScope::Workspace,
        space,
        RestoreSource::SavedActiveSpace,
    )
    .unwrap();
    assert_eq!((report.matched, report.unmatched), (3, 0));
    assert_eq!(tree(&engine, id), before);
}

fn named(pairs: &[(SpaceId, &str)]) -> HashMap<SpaceId, crate::sys::screen::DesktopName> {
    pairs
        .iter()
        .map(|(space, uuid)| (*space, crate::sys::screen::DesktopName::new(*uuid)))
        .collect()
}

/// `resolve`, with the names the window server gives the listed desktops, taken as the reactor
/// takes them after.
fn resolve_named(
    engine: &mut LayoutEngine,
    store: &mut WindowStore,
    current: &[(SpaceId, &str)],
    inventory: Inventory<'_>,
    names: &HashMap<SpaceId, crate::sys::screen::DesktopName>,
) {
    let size = CGSize::new(1200.0, 800.0);
    let current: Vec<_> = current.iter().map(|(s, d)| (*s, (*d).to_owned(), size)).collect();
    let inventory = inventory.iter().map(|(d, s)| ((*d).to_owned(), s.to_vec())).collect();
    engine.resolve_saved_spaces(store, &current, current.len(), &inventory, names);
    engine.note_space_names(names);
}

/// A reboot renumbers desktops, and an id one desktop had may come back as another's: a desktop
/// deleted before it shifts the rest along. By id, the second desktop's layout would land on the
/// third, and the third's on nothing; each saved desktop goes to the one carrying its name.
#[test]
fn a_reboot_that_shifts_desktop_ids_restores_each_desktop_by_name() {
    let settings = VirtualWorkspaceSettings::default();
    let [a, b, c, d] = [3, 4, 5, 6].map(SpaceId::new);
    let (first, second, third) = (win(1, 1), win(2, 2), win(3, 3));
    let (mut engine, mut store) =
        fresh(&settings, &[(a, "display"), (c, "display"), (d, "display")]);
    for (space, window) in [(a, first), (c, second), (d, third)] {
        let id = ws(&engine, space, 0);
        open(&mut engine, &mut store, id, window);
    }
    engine.note_space_names(&named(&[(a, "ONE"), (c, "TWO"), (d, "THREE")]));
    let ids = [a, c, d].map(|space| ws(&engine, space, 0));
    let file = engine.serialize_to_string(&store);

    let (mut engine, mut store) = boot(&settings, &file);
    resolve_named(
        &mut engine,
        &mut store,
        &[(a, "display")],
        &[("display", &[a, b, c])],
        &named(&[(a, "ONE"), (b, "TWO"), (c, "THREE")]),
    );
    let now: Vec<_> = ids.iter().map(|id| engine.workspaces[*id].space).collect();
    assert_eq!(now, vec![a, b, c]);
    assert_eq!(engine.space_name(b).map(|name| name.uuid.as_str()), Some("TWO"));
    for (space, window) in [(a, first), (b, second), (c, third)] {
        let target = ws(&engine, space, 0);
        store.insert_window(window, live_state(window));
        assert!(engine.workspaces.assign_window_to_workspace(&mut store, space, window, target));
        assert!(
            observe(&mut engine, &mut store, space, window, &evidence(window)),
            "{window:?} is restored on {space:?}"
        );
    }
}

/// A desktop away with its display, whose id macOS has since given to another desktop, is not
/// that desktop: its state waits, and comes back with the display under the id its name now has.
#[test]
fn a_desktop_whose_id_went_to_another_waits_for_its_name() {
    let settings = VirtualWorkspaceSettings::default();
    let (home, away, later) = (SpaceId::new(1), SpaceId::new(5), SpaceId::new(12));
    let (mut engine, mut store) = fresh(&settings, &[(home, "laptop"), (away, "monitor")]);
    let id = ws(&engine, away, 0);
    open(&mut engine, &mut store, id, win(5, 1));
    engine.note_space_names(&named(&[(home, "HOME"), (away, "AWAY")]));
    let file = engine.serialize_to_string(&store);

    let (mut engine, mut store) = boot(&settings, &file);
    resolve_named(
        &mut engine,
        &mut store,
        &[(home, "laptop")],
        &[("laptop", &[home, away])],
        &named(&[(home, "HOME"), (away, "STRANGER")]),
    );
    assert_ne!(
        engine.workspaces[id].space, away,
        "the stranger does not take the saved state"
    );
    assert!(engine.workspaces[id].space != home);
    assert_eq!(
        engine.space_name(away).map(|name| name.uuid.as_str()),
        Some("STRANGER")
    );

    resolve_named(
        &mut engine,
        &mut store,
        &[(home, "laptop"), (later, "monitor")],
        &[("laptop", &[home, away]), ("monitor", &[later])],
        &named(&[(home, "HOME"), (away, "STRANGER"), (later, "AWAY")]),
    );
    assert_eq!(engine.workspaces[id].space, later);
}

/// The names go into the file and come back out of it, so the next restart has them.
#[test]
fn desktop_names_survive_a_save() {
    let settings = VirtualWorkspaceSettings::default();
    let space = SpaceId::new(7);
    let (mut engine, store) = fresh(&settings, &[(space, "display")]);
    engine.note_space_names(&named(&[(space, "SEVEN")]));
    let file = engine.serialize_to_string(&store);
    assert!(file.contains("SEVEN"));
    let engine = LayoutEngine::deserialize_from_str(&file).unwrap();
    assert_eq!(
        engine.space_name(space).map(|name| name.uuid.as_str()),
        Some("SEVEN")
    );
}
