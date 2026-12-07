use super::*;
use crate::common::collections::HashSet;
use crate::model::virtual_workspace::WorkspaceTransferReason;

impl LayoutEngine {
    /// Prove saved native Spaces against the authoritative inventory. A saved SpaceId is a
    /// historical name, so until this has run it is a destination for nothing.
    ///
    /// Each saved Space is one of: listed under its saved name (kept, under whatever id it now
    /// has); still in the inventory (kept, wherever macOS now shows it); renumbered on a connected
    /// display (remapped through the display identity saved in the file); on a display that is not
    /// connected, or that shows no current Space (kept unresolved, and revisited here on every
    /// snapshot); or gone. A gone Space is dropped in per-display mode. In shared mode its catalog
    /// entries survive and move to a live desktop, as they would for a display departure, keeping
    /// their home.
    ///
    /// The name decides where there is one. macOS renumbers desktops across a reboot and revives
    /// a returning display's desktop under its old name and a new id, and it may give an id it has
    /// freed to another desktop. A saved id the inventory lists under another name is therefore
    /// not the saved desktop, and the id alone would have put one desktop's layout on another.
    ///
    /// Normal space switches never reach the body: a new current Space on a display is ordinarily
    /// a distinct layout, not a renamed old Space.
    pub fn resolve_saved_spaces(
        &mut self,
        window_store: &mut WindowStore,
        current_spaces: &[(SpaceId, String, CGSize)],
        expected_display_count: usize,
        inventory: &HashMap<String, Vec<SpaceId>>,
        names: &HashMap<SpaceId, crate::sys::screen::DesktopName>,
    ) {
        // The first forwarded snapshot can be empty or omit a display, and it disagrees with the
        // inventory while a display borrows a desktop. A display in native fullscreen has no
        // current Space, but its inventory still proves the Spaces it holds.
        if self.persistence.unresolved_spaces.is_empty()
            || expected_display_count == 0
            || inventory.values().filter(|spaces| !spaces.is_empty()).count()
                < expected_display_count
            || !current_spaces.iter().all(|(space, display, _)| {
                inventory.get(display).is_some_and(|spaces| spaces.contains(space))
                    && current_spaces.iter().filter(|(_, other, _)| other == display).count() == 1
                    && current_spaces.iter().filter(|(other, ..)| other == space).count() == 1
            })
        {
            return;
        }
        let saved = std::mem::take(&mut self.persistence.unresolved_spaces);
        let opened = std::mem::take(&mut self.persistence.awaiting_topology);
        let listed: HashSet<SpaceId> = inventory.values().flatten().copied().collect();

        // Each saved desktop the inventory lists under its saved name, and where.
        let by_name: HashMap<&str, SpaceId> = (names.iter())
            .filter(|(space, _)| listed.contains(space))
            .map(|(space, name)| (name.uuid.as_str(), *space))
            .collect();
        let mut named: Vec<(SpaceId, SpaceId)> = (saved.iter())
            .filter_map(|space| {
                let now = *by_name.get(self.space_names.get(space)?.uuid.as_str())?;
                Some((*space, now))
            })
            .collect();
        // Two saved desktops of one name are one desktop saved twice; the one still at its own id
        // is it, and the other is left to what its id says.
        named.sort_unstable_by_key(|&(old, new)| (new, old != new, old));
        named.dedup_by_key(|(_, new)| *new);
        let named_to: HashSet<SpaceId> = named.iter().map(|(_, new)| *new).collect();
        let is_named = |space: &SpaceId| named.iter().any(|(old, _)| old == space);
        // Saved desktops whose id the inventory lists as another desktop: under another name, or
        // under the name another saved desktop carries.
        let strangers: Vec<SpaceId> = (saved.iter().copied())
            .filter(|space| listed.contains(space) && !is_named(space))
            .filter(|space| {
                named_to.contains(space)
                    || (self.space_names.get(space))
                        .zip(names.get(space))
                        .is_some_and(|(saved, live)| saved.uuid != live.uuid)
            })
            .collect();
        // Every saved desktop leaving its id leaves it first, so no state lands on an id whose
        // own saved state has yet to move: across a reboot the ids shift along, each desktop
        // taking the id of another.
        let mut parked: HashMap<SpaceId, SpaceId> = HashMap::default();
        for space in (named.iter())
            .filter(|(old, new)| old != new)
            .map(|(old, _)| *old)
            .chain(strangers.iter().copied())
        {
            let spare = self.spare_space_id();
            self.remap_space(window_store, space, spare);
            parked.insert(space, spare);
        }
        for &(old, new) in &named {
            if old != new {
                self.remap_space(window_store, parked[&old], new);
            }
        }
        let exists = |space: &SpaceId| {
            listed.contains(space) && !parked.contains_key(space) || is_named(space)
        };

        // Without a name, the display the file saw a desktop on is the evidence.
        let proposed: Vec<(SpaceId, SpaceId)> = current_spaces
            .iter()
            .filter_map(|(current, display, _)| {
                let old = *self.display_last_space.get(display)?;
                (old != *current
                    && saved.contains(&old)
                    && !self.space_names.contains_key(&old)
                    && !named_to.contains(current))
                .then_some((old, *current))
            })
            .collect();
        // Two displays claiming one Space prove nothing. A Space that still exists keeps its name
        // wherever macOS shows it: changing the main display moves desktops, windows and all,
        // between displays without renumbering them. Destinations are current, so they are distinct
        // and, having no saved state, never another remap's source.
        let remaps: Vec<_> = (proposed.iter().copied())
            .filter(|(old, new)| {
                proposed.iter().filter(|(other, _)| other == old).count() == 1
                    && !exists(old)
                    && !saved.contains(new)
            })
            .collect();
        for &(old, new) in &remaps {
            self.remap_space(window_store, old, new);
        }

        let shared = self.workspaces.settings.mode == WorkspaceMode::Global;
        let stayed_single_display = expected_display_count == 1
            && self.workspaces.effective_mode() == WorkspaceMode::PerDisplay;
        for space in saved {
            if remaps.iter().any(|(old, _)| *old == space) || exists(&space) {
                continue;
            }
            // A stranger's state waits under the id it was parked at, and resolves by its name.
            let space = parked.get(&space).copied().unwrap_or(space);
            let display = self.display_uuid_for_space(space).map(str::to_owned).or_else(|| {
                self.workspaces
                    .workspaces_on(space)
                    .find_map(|id| self.workspaces[id].preferred_display.clone())
            });
            let live_display = display.as_ref().and_then(|display| {
                current_spaces.iter().find(|(_, current, _)| current == display)
            });
            // A desktop initialized while inactive may have no saved display.
            // When restoring a local catalog, that alone cannot prove a display departure.
            let local_loss = stayed_single_display
                && (live_display.is_some() || (display.is_none() && !current_spaces.is_empty()));
            if shared && !local_loss {
                // A connected display with no current Space may yet show a renumbered successor.
                let connected = display.as_ref().is_some_and(|d| inventory.contains_key(d));
                let fallback = current_spaces.first().filter(|_| !connected);
                let Some(&(target, _, size)) = live_display.or(fallback) else {
                    self.persistence.unresolved_spaces.insert(space);
                    continue;
                };
                for id in self.workspaces.workspace_ids(space) {
                    let _ = self.transfer_workspace(
                        window_store,
                        id,
                        target,
                        size,
                        None,
                        WorkspaceTransferReason::DisplayDeparture,
                    );
                }
            } else if display.is_some() && live_display.is_none() {
                self.persistence.unresolved_spaces.insert(space);
            } else {
                for id in self.workspaces.remove_space(space) {
                    window_store.remap_workspace(id, None);
                    self.forget_workspace(id);
                }
                self.space_display_map.remove(&space);
                self.display_last_space.retain(|_, last| *last != space);
            }
        }
        if opened {
            self.settle_awaited_windows(window_store);
        }
    }

    /// Take the names the window server gives the desktops it lists now. A desktop whose saved
    /// state is not yet proven keeps its saved name: its id may be one macOS has since given to
    /// another desktop, which is what the saved name is there to tell. A name is kept only while
    /// something here is keyed by its desktop.
    pub fn note_space_names(&mut self, live: &HashMap<SpaceId, crate::sys::screen::DesktopName>) {
        for (space, name) in live {
            if !self.persistence.unresolved_spaces.contains(space) {
                self.space_names.insert(*space, name.clone());
            }
        }
        let held: HashSet<SpaceId> = (self.workspaces.workspaces.values())
            .map(|workspace| workspace.space)
            .chain(self.space_display_map.keys().copied())
            .collect();
        self.space_names
            .retain(|space, _| live.contains_key(space) || held.contains(space));
    }

    /// An id no desktop has, to hold a saved desktop's state while it changes ids. One that is
    /// still unresolved when this returns is saved under it, and found again by its name.
    fn spare_space_id(&self) -> SpaceId {
        (0..)
            .map(|offset| SpaceId::new(u64::MAX - offset))
            .find(|space| {
                !self.space_names.contains_key(space)
                    && !self.space_display_map.contains_key(space)
                    && !self.persistence.unresolved_spaces.contains(space)
                    && self
                        .workspaces
                        .workspaces
                        .values()
                        .all(|workspace| workspace.space != *space)
            })
            .expect("some id is free")
    }
}
