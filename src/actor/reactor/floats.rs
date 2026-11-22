//! Floats stay where the user puts them (DR-10).
//!
//! Upstream lays a float out at the frame it stored for it, and stores what
//! an app reports when it moves. Some apps never report their main window
//! moving over accessibility (Lightroom), so that record goes stale, and the
//! next arrange wrote the window back to wherever rift last saw it. The window
//! server is asked instead, before every arrange.

use super::Reactor;
use crate::actor::app::WindowId;
use crate::sys::geometry::SameAs;
use crate::sys::window_server::{self, WindowServerId};

impl Reactor {
    /// Bring rift's record of every floating window in line with the window
    /// server before a layout pass, and a float on a shown workspace keeps
    /// the frame it has.
    pub(crate) fn refresh_floating_frames_from_window_server(&mut self) {
        let floats: Vec<(WindowId, WindowServerId)> = self
            .state
            .windows
            .iter_windows()
            .filter(|(wid, _)| self.layout_manager.layout_engine.is_window_floating(*wid))
            .filter_map(|(wid, state)| state.info.sys_id.map(|wsid| (wid, wsid)))
            .collect();
        for (wid, wsid) in floats {
            // A window the server has not laid out yet (a panel being
            // created, a window ordered out) reports an empty frame. That is
            // the absence of a frame, not a frame; adopting it made the next
            // layout pass write a 0x0 window to the middle of the screen.
            let Some(frame) = window_server::live_window_frame(wsid)
                .filter(|frame| frame.size.width > 0.0 && frame.size.height > 0.0)
            else {
                continue;
            };
            // Rift moving the window itself, by a write still in flight or a
            // drag, is not the user's doing.
            if self.is_dragging_window(wid)
                || self
                    .transaction_manager
                    .get_target_frame(wsid)
                    .is_some_and(|target| !target.same_as(frame))
            {
                continue;
            }
            let Some(window) = self.state.windows.window_mut(wid) else {
                continue;
            };
            if window.frame_monotonic.same_as(frame) {
                continue;
            }
            window.frame_monotonic = frame;
            // Only on a workspace being shown: a float parked off screen for
            // a hidden workspace keeps the frame it goes back to.
            if let Some(space) = self.assigned_space_for_window_id(wid)
                && self.is_space_active(space)
                && let Some(workspace) = self.state.windows.workspace_for_window(wid)
                && self.layout_manager.layout_engine.workspaces().is_window_in_active_workspace(
                    &self.state.windows,
                    space,
                    wid,
                )
            {
                self.layout_manager.layout_engine.store_floating_position(workspace, wid, frame);
            }
        }
    }
}
