//! The tile halo's requests (UI-06, UI-07): a ring around a window that has
//! just joined the tiling tree or left it, by the float toggle or by opening
//! into it. The halo actor draws; this decides when, and where the ring goes.

use std::time::{Duration, Instant, SystemTime};

use tracing::debug;

use super::{Changes, Reactor};
use crate::actor::app::{WindowId, pid_t};
use crate::common::collections::HashMap;
use crate::common::config::LayoutMode;
use crate::layout_engine::LayoutEvent;
use crate::sys::screen::SpaceId;

/// How long a just-opened window waits for the layout to place it before a
/// later placement no longer counts as its arrival. An app may create its
/// window hidden and show it once its content has loaded, which takes Claude
/// a couple of seconds after launch.
const OPENED_WINDOW_TTL: Duration = Duration::from_secs(10);

pub(super) struct HaloState {
    /// Windows just opened, by when rift first saw them, until the layout
    /// places them. One that lands in the tree flashes the tile halo
    /// (`tile_halo.on_open`). See `note_window_opened`.
    pub(super) opened_windows: HashMap<WindowId, Instant>,
    /// When this reactor started, by the wall clock, which an app's launch
    /// date is measured in. An app that was already running then has its
    /// windows discovered, not opened.
    pub(super) started_at: SystemTime,
}

impl Default for HaloState {
    fn default() -> Self {
        Self {
            opened_windows: HashMap::default(),
            started_at: SystemTime::now(),
        }
    }
}

impl Reactor {
    /// Records that the user has just opened `wid`, so its first landing in
    /// the tree flashes the halo. Not while macOS is still changing the
    /// displays or a wake is settling: windows turning up then are macOS
    /// reporting what it already had.
    pub(super) fn note_window_opened(&mut self, wid: WindowId) {
        if self.refreshes_blocked() {
            return;
        }
        let now = Instant::now();
        self.halo
            .opened_windows
            .retain(|_, at| now.duration_since(*at) < OPENED_WINDOW_TTL);
        self.halo.opened_windows.insert(wid, now);
    }

    /// Whether `pid` was launched after this reactor started. A process the
    /// kernel cannot date counts as already running, so a doubt never
    /// flashes.
    pub(super) fn app_launched_since_start(&self, pid: pid_t) -> bool {
        crate::sys::process::start_time(pid).is_some_and(|started| started > self.halo.started_at)
    }

    /// The window a layout event may be putting into the tree for the first
    /// time since it was opened, and the desktop it is going to. Read before
    /// the engine sees the event; `flash_opened_window_if_tiled` reads the
    /// answer after the arrange.
    pub(super) fn window_opening_into_tree(
        &mut self,
        event: &LayoutEvent,
    ) -> Option<(SpaceId, WindowId)> {
        let (space, window) = match event {
            LayoutEvent::WindowAdded(space, window) => (*space, *window),
            LayoutEvent::WindowObserved(space, resolved) => (*space, resolved.info.window_id),
            _ => return None,
        };
        let opened_at = *self.halo.opened_windows.get(&window)?;
        if opened_at.elapsed() >= OPENED_WINDOW_TTL {
            self.halo.opened_windows.remove(&window);
            return None;
        }
        if self.layout_manager.layout_engine.is_window_tiled(window) {
            return None;
        }
        Some((space, window))
    }

    /// Flashes the halo over a just-opened window the event landed in the
    /// tree. Called after the arrange that gave it its frame, which is where
    /// the ring has to be drawn.
    ///
    /// Only on a desktop a display is showing: the arrange has no reason to
    /// visit any other, so the frame there is wherever the app opened the
    /// window, and the ring would outline another desktop's windows. A
    /// floating layout has no tree to join, so nothing there flashes either.
    pub(super) fn flash_opened_window_if_tiled(&mut self, space: SpaceId, window: WindowId) {
        let engine = &self.layout_manager.layout_engine;
        if !engine.is_window_tiled(window)
            || engine.active_layout_mode_at(space) == LayoutMode::Floating
        {
            return;
        }
        self.halo.opened_windows.remove(&window);
        if !self.config.settings.ui.tile_halo.on_open
            || self.space_state.screens.iter().all(|screen| screen.space != Some(space))
        {
            return;
        }
        self.flash_tile_halo(window, true);
    }

    /// Flashes the halo over a window that has just moved into or out of the
    /// tiling tree: by the float toggle, or by opening into it.
    pub(super) fn flash_tile_halo(&mut self, wid: WindowId, tiled: bool) {
        if !self.config.settings.ui.tile_halo.enabled {
            return;
        }
        // A window set aside -- minimised, hidden, in native fullscreen --
        // keeps its leaf and has no tile to ring.
        if tiled && !self.layout_manager.layout_engine.is_window_tiled(wid) {
            return;
        }
        // `frame_monotonic`, not the live window server frame: arrange sets
        // it to the target, while the server is still showing wherever an
        // animation has got to. The ring has to land on the frame the window
        // is going to have, or it outlines empty desktop.
        let Some(frame) = self.state.windows.window(wid).map(|window| window.frame_monotonic)
        else {
            return;
        };
        let Some(screen) = self.screen_for_point(frame.mid()).map(|screen| screen.frame) else {
            debug!(?wid, ?frame, "tile halo skipped: no screen holds the window");
            return;
        };
        let kind = if tiled {
            crate::ui::tile_halo::HaloKind::Tiled {
                stack_members: self.stack_members_of(wid),
            }
        } else {
            crate::ui::tile_halo::HaloKind::Floated
        };
        if let Some(tx) = &self.communication_manager.tile_halo_tx {
            tx.send(crate::actor::tile_halo::Event::Flash { screen, frame, kind });
        }
    }

    /// How many windows share `wid`'s stack, itself included, counting only
    /// the ones taking part: a member set aside is not drawn. 0 when it is
    /// not in one.
    fn stack_members_of(&self, wid: WindowId) -> usize {
        let Some(space) = self.assigned_space_for_window_id(wid) else {
            return 0;
        };
        let members = self.layout_manager.layout_engine.stack_members_taking_part(space, wid);
        if members.len() > 1 { members.len() } else { 0 }
    }

    /// The halo's work once arrange is done: the toggle's ring, and the ring
    /// for each window that opened into the tree. Deliberately not gated on
    /// the arrange having moved anything: a window that already sat on the
    /// frame the layout hands it moves nothing, and that is precisely the
    /// case the halo exists to speak for.
    pub(super) fn flash_halos_after_arrange(&mut self, changes: &mut Changes) {
        // A drag holds the arrange back, so a toggle given meanwhile would
        // flash on the frame the window is leaving; it flashes once the drag
        // is over and the window placed.
        if self.is_in_drag() {
            if let Some(halo) = changes.post_arrange_halo.take() {
                self.drag_manager.pointer_drags.halo = Some(halo);
            }
        } else if let Some(halo) = self.drag_manager.pointer_drags.halo.take() {
            changes.post_arrange_halo.get_or_insert(halo);
        }
        if let Some((window, tiled)) = changes.post_arrange_halo.take() {
            self.flash_tile_halo(window, tiled);
        }
        for (space, window) in std::mem::take(&mut changes.opened_into_tree) {
            self.flash_opened_window_if_tiled(space, window);
        }
    }
}
