use std::collections::btree_map::Entry as BTreeEntry;
use std::collections::hash_map::Entry;

use super::*;
use crate::layout_engine::systems::{WindowChange, WindowQuery};
use crate::layout_engine::workspaces::{PerSizeLayouts, WorkspaceLayoutState};

/// The merged format: upstream's schema 5 with a place for the display archive (below). It is a
/// number neither side had written, the fork's last being 3 and upstream's 5, so a build of either
/// refuses the file instead of misreading it (decision 10 of the v0.8.6 merge).
pub(super) const CURRENT_SCHEMA_VERSION: u32 = 6;

/// The fork's schema 3, which upstream's schema 3 is not. The fork kept `workspace_layouts`, keyed
/// by workspace alone and with a tree per display size; upstream's 3 moved layout state into the
/// workspaces and has no `workspace_layouts` at all. The numbers collide, so the two are told apart
/// by the shape of that map, never by the number.
const FORK_SCHEMA_VERSION: u32 = 3;

fn legacy_schema_version() -> u32 { 0 }

/// Layout state kept beside the workspaces rather than in them, as files from before upstream's
/// schema 3 and the fork's schema 3 both have it. Its keys say which of the two a file is, so the
/// map is held raw until `read` has looked at them. It is normalized before any runtime use.
#[derive(Default)]
pub(super) struct LegacyWorkspaceLayouts(Option<Box<ron::value::RawValue>>);

impl<'de> Deserialize<'de> for LegacyWorkspaceLayouts {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        Box::<ron::value::RawValue>::deserialize(deserializer).map(|raw| Self(Some(raw)))
    }
}

/// The two shapes `workspace_layouts` has had.
enum LegacyLayouts {
    /// Keyed by native Space and workspace: upstream's schemas below 3, and the fork's schema 2,
    /// which is the merge base's.
    BySpace(HashMap<(SpaceId, VirtualWorkspaceId), WorkspaceLayoutState>),
    /// Keyed by workspace alone, with a tree per display size: the fork's schema 3 (`936ec54b`).
    ByWorkspace(HashMap<VirtualWorkspaceId, PerSizeLayouts>),
}

impl LegacyWorkspaceLayouts {
    fn read(&self) -> anyhow::Result<Option<LegacyLayouts>> {
        #[derive(Deserialize)]
        struct BySpace {
            map: HashMap<(SpaceId, VirtualWorkspaceId), WorkspaceLayoutState>,
        }
        #[derive(Deserialize)]
        struct ByWorkspace {
            map: HashMap<VirtualWorkspaceId, PerSizeLayouts>,
        }
        let Some(raw) = &self.0 else {
            return Ok(None);
        };
        // An empty map reads as either; it carries nothing to migrate.
        let by_space = match raw.into_rust::<BySpace>() {
            Ok(layouts) => return Ok(Some(LegacyLayouts::BySpace(layouts.map))),
            Err(error) => error,
        };
        match raw.into_rust::<ByWorkspace>() {
            Ok(layouts) => Ok(Some(LegacyLayouts::ByWorkspace(layouts.map))),
            Err(by_workspace) => Err(anyhow::anyhow!(
                "invalid workspace layouts: neither keyed by native space and workspace \
                 ({by_space}) nor by workspace ({by_workspace})"
            )),
        }
    }
}

/// Saved identity evidence. Files keep these flattened at the top level.
#[derive(Serialize, Deserialize, Default)]
pub(super) struct PersistedIdentities {
    #[serde(default, rename = "persisted_windows")]
    windows: BTreeMap<WindowId, WindowFingerprint>,
    /// Native space active when an explicit save was requested.
    ///
    /// A layout file contains every initialized native space. This hint makes a portable file's
    /// intended source unambiguous when its SpaceIds do not exist in the current session.
    #[serde(default)]
    saved_active_space: Option<u64>,
}

/// Owned, versioned representation of the layout file, and the validated snapshot a restore works
/// from once `parse` has returned it.
///
/// Keep this type independent from runtime-only `LayoutEngine` fields. Adding an engine cache,
/// service, or transient index must never silently alter the persistence schema again.
#[derive(Deserialize)]
pub(super) struct PersistedLayout {
    #[serde(default = "legacy_schema_version")]
    pub(super) schema_version: u32,
    #[serde(default)]
    workspace_layouts: LegacyWorkspaceLayouts,
    floating: FloatingManager,
    floating_positions: Box<ron::value::RawValue>,
    #[serde(rename = "virtual_workspace_manager")]
    pub(super) workspaces: WorkspaceStore,
    #[serde(default)]
    space_display_map: HashMap<SpaceId, Option<String>>,
    #[serde(default)]
    pub(super) display_last_space: HashMap<String, SpaceId>,
    /// The window server's name for each saved desktop. Absent from files written before names
    /// were read, whose desktops resolve by id and display alone.
    #[serde(default)]
    space_names: HashMap<SpaceId, crate::sys::screen::DesktopName>,
    /// Schema 6's place for the display record's archive: what a display that is away took with
    /// it, so a restart of rift while it is away does not cost its return (DC-01, DC-18). Read
    /// leniently: an archive this build cannot read is dropped with a warning rather than costing
    /// the rest of the file, as a build before it dropped one it did not know.
    #[serde(default, deserialize_with = "lenient_display_archive")]
    display_archive: Option<crate::model::display_archive::SavedDisplayArchive>,
    #[serde(flatten)]
    identities: PersistedIdentities,
    /// Every saved window, each at exactly one location. Filled by `parse`.
    #[serde(skip)]
    pub(super) pending: HashMap<WindowId, SavedWindow>,
}

/// Borrowed serialization view, avoiding a deep clone of every layout tree during save.
#[derive(Serialize)]
struct PersistedLayoutRef<'a> {
    schema_version: u32,
    floating: &'a FloatingManager,
    floating_positions: &'a FloatingPositionStore,
    #[serde(rename = "virtual_workspace_manager")]
    workspaces: &'a WorkspaceStore,
    space_display_map: &'a HashMap<SpaceId, Option<String>>,
    display_last_space: &'a HashMap<String, SpaceId>,
    #[serde(skip_serializing_if = "HashMap::is_empty")]
    space_names: &'a HashMap<SpaceId, crate::sys::screen::DesktopName>,
    /// See `PersistedLayout::display_archive`.
    #[serde(skip_serializing_if = "Option::is_none")]
    display_archive: Option<&'a crate::model::display_archive::SavedDisplayArchive>,
    #[serde(flatten)]
    identities: &'a PersistedIdentities,
}

impl PersistedLayout {
    pub(super) fn saved_active_space(&self) -> Option<SpaceId> {
        self.identities.saved_active_space.map(SpaceId::new)
    }

    /// Read and fully validate a layout file. Whatever fails here has touched no live state.
    pub(super) fn parse(buf: &str) -> anyhow::Result<Self> {
        let mut persisted: Self = match ron::from_str(buf) {
            Ok(persisted) => persisted,
            Err(original_error) => {
                let Some(migrated) = migrate_legacy_layout_system_tags(buf) else {
                    return Err(original_error.into());
                };
                ron::from_str(&migrated).map_err(|migration_error| {
                    anyhow::anyhow!(
                        "could not parse layout file ({original_error}); compatibility migration also failed ({migration_error})"
                    )
                })?
            }
        };
        if persisted.schema_version > CURRENT_SCHEMA_VERSION {
            return Err(anyhow::anyhow!(
                "layout schema version {} is newer than supported version {}",
                persisted.schema_version,
                CURRENT_SCHEMA_VERSION,
            ));
        }
        persisted.workspaces.migrate_legacy_activation();
        persisted
            .workspaces
            .validate_persisted_topology()
            .map_err(|error| anyhow::anyhow!("invalid workspace topology: {error}"))?;
        // Unknown preview-only metadata (including display_fallback) is ignored
        // by serde. Keep its workspace identity rather than guessing whether it
        // has since become intentional user state.
        persisted.workspaces.normalize_loaded_names();
        persisted.migrate_workspace_layouts()?;
        if let Some((window, _)) = persisted.identities.windows.iter().find(|(_, saved)| {
            !saved.width.is_finite()
                || !saved.height.is_finite()
                || saved.width < 0.0
                || saved.height < 0.0
        }) {
            anyhow::bail!("window {window:?} has an invalid persisted size");
        }
        let positions = persisted.migrate_floating_positions()?;
        positions
            .validate_persisted(&persisted.workspaces)
            .map_err(|error| anyhow::anyhow!("invalid floating positions: {error}"))?;
        persisted.resolve_locations(positions);
        Ok(persisted)
    }

    fn migrate_workspace_layouts(&mut self) -> anyhow::Result<()> {
        let missing = |id: VirtualWorkspaceId| {
            anyhow::anyhow!(
                "invalid workspace layouts: layout state references missing workspace {id:?}"
            )
        };
        match std::mem::take(&mut self.workspace_layouts).read()? {
            None => {}
            Some(LegacyLayouts::BySpace(map)) => {
                for ((space, id), state) in map {
                    let workspace =
                        self.workspaces.workspaces.get_mut(id).ok_or_else(|| missing(id))?;
                    if workspace.space != space {
                        return Err(anyhow::anyhow!(
                            "invalid workspace layouts: workspace {id:?} is stored under the wrong native space"
                        ));
                    }
                    if self.schema_version >= 3 {
                        return Err(anyhow::anyhow!(
                            "invalid workspace layouts: legacy layout state in schema 3"
                        ));
                    }
                    workspace.layout_state = state;
                }
            }
            Some(LegacyLayouts::ByWorkspace(map)) => {
                // Only the fork's schema 3 ever keyed the map by workspace alone. In a file
                // claiming any other number it is damage, not a format, and reading it as the
                // fork's would be a guess.
                if !map.is_empty() && self.schema_version != FORK_SCHEMA_VERSION {
                    return Err(anyhow::anyhow!(
                        "invalid workspace layouts: layout state keyed by workspace is the fork's \
                         schema {FORK_SCHEMA_VERSION}, and this file is schema {}",
                        self.schema_version
                    ));
                }
                // The fork's 2 to 3 migration rewrote only these keys (PE-08), so the rest of
                // the file is the shape upstream's own readers already take below schema 4.
                for (id, sizes) in map {
                    let workspace =
                        self.workspaces.workspaces.get_mut(id).ok_or_else(|| missing(id))?;
                    workspace.layout_state = sizes.fold();
                }
            }
        }
        self.workspaces
            .validate_layouts()
            .map_err(|error| anyhow::anyhow!("invalid workspace layouts: {error}"))
    }

    fn migrate_floating_positions(&self) -> anyhow::Result<FloatingPositionStore> {
        if self.schema_version >= 4 {
            return Ok(self.floating_positions.into_rust::<FloatingPositionStore>()?);
        }
        // Versionless files produced by current tools also remain readable.
        if let Ok(current) = self.floating_positions.into_rust::<FloatingPositionStore>() {
            return Ok(current);
        }
        // Validate legacy native keys before discarding the redundant ownership dimension.
        #[serde_with::serde_as]
        #[derive(Deserialize)]
        struct LegacyPositions {
            #[serde_as(as = "HashMap<_, crate::sys::geometry::CGRectDef>")]
            positions: HashMap<(SpaceId, VirtualWorkspaceId, WindowId), CGRect>,
        }
        let legacy = self.floating_positions.into_rust::<LegacyPositions>()?;
        let mut positions = FloatingPositionStore::default();
        for ((space, workspace, window), frame) in legacy.positions {
            if self
                .workspaces
                .workspaces
                .get(workspace)
                .is_none_or(|owner| owner.space != space)
            {
                anyhow::bail!(
                    "invalid floating positions: legacy frame is stored under the wrong native Space"
                );
            }
            positions.store(workspace, window, frame);
        }
        Ok(positions)
    }

    /// Give every saved window exactly one location in a single pass over the file, so nothing
    /// downstream traverses a tree to find one or repairs a second representation.
    ///
    /// Old snapshots can represent a window as both tiled and floating, or in several trees. A
    /// floating marker needs a frame to agree with it; otherwise tiled ownership wins. A serialized
    /// identity without a fingerprint has no evidence with which to match a live window, and a
    /// fingerprint without a location has nowhere to restore it to: both are dropped here.
    fn resolve_locations(&mut self, positions: FloatingPositionStore) {
        let marked = self.floating.take_persisted_windows();
        let windows = &mut self.identities.windows;
        let pending = &mut self.pending;
        for (workspace, window, frame) in positions.into_sorted() {
            if marked.contains(&window)
                && let BTreeEntry::Occupied(entry) = windows.entry(window)
            {
                pending.insert(window, SavedWindow {
                    fingerprint: entry.remove(),
                    workspace,
                    frame: Some(frame),
                });
            }
        }
        for workspace in self.workspaces.catalog().collect::<Vec<_>>() {
            let entry = &mut self.workspaces[workspace];
            let members: Vec<_> = (entry.layout_state.all_layouts())
                .flat_map(|layout| entry.layout_system.windows(layout, WindowQuery::All))
                .collect();
            for window in members {
                let keep = match pending.entry(window) {
                    Entry::Occupied(saved) => {
                        saved.get().workspace == workspace && saved.get().frame.is_none()
                    }
                    Entry::Vacant(slot) => windows.remove(&window).is_some_and(|fingerprint| {
                        slot.insert(SavedWindow {
                            fingerprint,
                            workspace,
                            frame: None,
                        });
                        true
                    }),
                };
                if !keep {
                    entry.layout_system.update(WindowChange::Remove(window));
                }
            }
            if entry
                .last_focused()
                .is_some_and(|window| pending.get(&window).is_none_or(|s| s.workspace != workspace))
            {
                entry.set_last_focused(None);
            }
        }
        if self
            .floating
            .last_focus()
            .is_some_and(|window| pending.get(&window).is_none_or(|saved| saved.frame.is_none()))
        {
            self.floating.set_last_focus(None);
        }
    }

    pub(super) fn into_engine(self) -> LayoutEngine {
        LayoutEngine {
            scroll_boundary: None,
            native_layouts: HashMap::default(),
            native_reconcile_batch: None,
            evicted: HashMap::default(),
            floating: self.floating,
            floating_positions: FloatingPositionStore::default(),
            app_rules: AppRuleEngine::default(),
            focused_window: None,
            window_layout_constraints: Default::default(),
            workspaces: self.workspaces,
            layout_settings: LayoutSettings::default(),
            space_display_map: self.space_display_map,
            display_last_space: self.display_last_space,
            space_names: self.space_names,
            persistence: PersistenceState {
                pending: self.pending,
                display_archive: self.display_archive,
                ..PersistenceState::default()
            },
        }
    }
}

/// `PersistedLayout::display_archive`, which a damaged or newer archive must not turn into a
/// file that does not load.
fn lenient_display_archive<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<crate::model::display_archive::SavedDisplayArchive>, D::Error> {
    let raw = Option::<Box<ron::value::RawValue>>::deserialize(deserializer)?;
    Ok(raw.and_then(|raw| match raw.into_rust() {
        Ok(archive) => Some(archive),
        Err(error) => {
            tracing::warn!(%error, "Could not read the layout file's display archive; leaving it out");
            None
        }
    }))
}

impl LayoutEngine {
    /// Serialize one coherent snapshot. This observes the engine: identities come from the window
    /// store, and pending windows keep their saved evidence until they are matched or discarded.
    pub(super) fn snapshot_string(
        &self,
        window_store: &WindowStore,
        active_space: Option<SpaceId>,
    ) -> String {
        self.snapshot_string_with(
            window_store,
            active_space,
            self.persistence.display_archive.as_ref(),
        )
    }

    /// `snapshot_string`, with the display archive to write, if any. The record's own snapshots
    /// of the desktops it holds carry none: an archive inside each would nest a copy of every
    /// earlier one.
    pub(super) fn snapshot_string_with(
        &self,
        window_store: &WindowStore,
        active_space: Option<SpaceId>,
        display_archive: Option<&crate::model::display_archive::SavedDisplayArchive>,
    ) -> String {
        // A workspace the catalog no longer reaches is reachable from nothing a restore reads, and
        // a file holding one fails the loader's topology check, which the save runs first. Left
        // in, one such workspace stopped every save for the rest of the uptime (PE-04). The live
        // engine keeps it: a stale key held elsewhere must still resolve.
        let mut detached = self.workspaces.unindexed_workspaces();
        // The copy goes through the file's own representation, which every layout system is
        // tested to round-trip. Should that ever fail, the store is written as it is and the
        // save's validation says why, as it did before the copy existed.
        let pruned = (!detached.is_empty())
            .then(|| ron::ser::to_string(&self.workspaces).ok())
            .flatten()
            .and_then(|serialized| ron::from_str::<WorkspaceStore>(&serialized).ok())
            .map(|mut copy| {
                // Not part of the file, but the activation repair reads the mode.
                copy.settings = self.workspaces.settings.clone();
                copy.layout_settings = self.workspaces.layout_settings.clone();
                copy.drop_unindexed_workspaces();
                copy
            });
        if pruned.is_none() {
            detached.clear();
        }
        let workspaces = pruned.as_ref().unwrap_or(&self.workspaces);
        let mut floating = FloatingPositionStore::default();
        let mut identities = PersistedIdentities {
            // Never write an origin hint that has no corresponding saved layout. A stale
            // native-space observation is worse than no hint because it makes a portable file look
            // unambiguous.
            saved_active_space: active_space
                .filter(|space| workspaces.layout_spaces().contains(space))
                .map(|space| space.get()),
            ..PersistedIdentities::default()
        };
        for (&window, saved) in &self.persistence.pending {
            if detached.contains(&saved.workspace) {
                continue;
            }
            identities.windows.insert(window, saved.fingerprint.clone());
            if let Some(frame) = saved.frame {
                floating.store(saved.workspace, window, frame);
            }
        }
        for (window, state) in window_store.iter_windows() {
            // An unassigned window has no restorable location, and tiled windows carry no frame.
            let Some(workspace) = window_store
                .workspace_for_window(window)
                .filter(|workspace| !detached.contains(workspace))
            else {
                continue;
            };
            identities.windows.insert(window, WindowFingerprint::of(window, state));
            if self.floating.is_floating(window) {
                // A hidden window's live frame is its parked position, not its placement.
                let stored = self.floating_positions.get(workspace, window).filter(|_| {
                    self.workspaces.active_workspace(self.workspaces[workspace].space)
                        != Some(workspace)
                });
                floating.store(workspace, window, stored.unwrap_or(state.frame_monotonic));
            }
        }
        ron::ser::to_string(&PersistedLayoutRef {
            schema_version: CURRENT_SCHEMA_VERSION,
            floating: &self.floating.persisted_view(floating.positioned_windows()),
            floating_positions: &floating,
            workspaces,
            space_display_map: &self.space_display_map,
            display_last_space: &self.display_last_space,
            space_names: &self.space_names,
            display_archive,
            identities: &identities,
        })
        .expect("persisted layout serialization must support all engine layout state")
    }
}

pub(super) fn migrate_legacy_layout_system_tags(input: &str) -> Option<String> {
    const TAGS: [(&str, &str); 5] = [
        ("(kind:\"traditional\",", "traditional(("),
        ("(kind:\"bsp\",", "bsp(("),
        ("(kind:\"master_stack\",", "master_stack(("),
        ("(kind:\"scrolling\",", "scrolling(("),
        ("(kind:\"stack\",", "stack(("),
    ];

    let mut output = String::with_capacity(input.len());
    let mut cursor = 0;
    let mut changed = false;
    while cursor < input.len() {
        let Some((start, needle, replacement)) = TAGS
            .iter()
            .filter_map(|(needle, replacement)| {
                input[cursor..]
                    .find(needle)
                    .map(|offset| (cursor + offset, *needle, *replacement))
            })
            .min_by_key(|(start, _, _)| *start)
        else {
            output.push_str(&input[cursor..]);
            break;
        };

        let mut depth = 0usize;
        let mut in_string = false;
        let mut escaped = false;
        let mut end = None;
        for (offset, ch) in input[start..].char_indices() {
            if in_string {
                if escaped {
                    escaped = false;
                } else if ch == '\\' {
                    escaped = true;
                } else if ch == '"' {
                    in_string = false;
                }
                continue;
            }
            match ch {
                '"' => in_string = true,
                '(' => depth += 1,
                ')' => {
                    depth = depth.saturating_sub(1);
                    if depth == 0 {
                        end = Some(start + offset);
                        break;
                    }
                }
                _ => {}
            }
        }
        let end = end?;
        output.push_str(&input[cursor..start]);
        output.push_str(replacement);
        output.push_str(&input[start + needle.len()..end]);
        output.push_str("))");
        cursor = end + 1;
        changed = true;
    }
    changed.then_some(output)
}
