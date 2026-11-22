//! The fork's admission rules, on top of upstream's centralised admission
//! (PR 702): a rejected window judged again when it matters (WL-02), and a
//! focused-window command that would act on the wrong window refused
//! instead (WL-13, IC-02).

use tracing::{info, trace};

use super::{Changes, Reactor};
use crate::actor::app::{WindowId, WindowInfo};
use crate::layout_engine::{LayoutCommand, LayoutEvent};
use crate::sys::axuielement::AX_WINDOW_ROLE;
use crate::sys::window_server;

/// A window rift has already taken as standard is not turned away again by
/// a report that still describes a root AXWindow (WL-04). JetBrains apps
/// re-report their document window as `AXDialog` for as long as one of their
/// own modals is up -- the same window, same id, still a resizable root
/// AXWindow, called a dialog because it has a sheet over it. Taken at face
/// value that sets the IDE aside on every Cmd+Shift+K and reflows every
/// window beside it, and only some later inventory puts it back. The whole
/// shape half of such a report is dropped, not just the flag: `WindowInfo`
/// blanks `bundle_id` and `path` for a window it thinks is not standard, and
/// app rules match on the subrole, so keeping half of it would leave the
/// window described as something rift is not treating it as. A promotion is
/// still believed, and a window that has genuinely changed shape -- another
/// role, no longer root -- is still set aside.
pub(super) fn keep_shape_under_a_modal(existing: &WindowInfo, report: &mut WindowInfo) {
    let shadowed_by_a_modal = existing.is_standard
        && !report.is_standard
        && report.is_root
        && report.ax_role.as_deref() == Some(AX_WINDOW_ROLE);
    if !shadowed_by_a_modal {
        return;
    }
    trace!(
        subrole = ?report.ax_subrole,
        "Keeping an admitted window a modal re-reports as non-standard"
    );
    report.is_standard = existing.is_standard;
    report.bundle_id = existing.bundle_id.clone();
    report.path = existing.path.clone();
    report.ax_role = existing.ax_role.clone();
    report.ax_subrole = existing.ax_subrole.clone();
}

impl Reactor {
    /// A tracked window rift turned away is judged again as it is now. If it
    /// passes, it enters the layout as a window just created would. Returns
    /// whether it was admitted here (WL-02).
    pub(super) fn readmit_rejected_window(&mut self, changes: &mut Changes, wid: WindowId) -> bool {
        let Some(window) = self.state.windows.window(wid) else {
            return false;
        };
        if self.state.windows.is_admitted(wid) || !self.state.windows.can_reconcile_admission(wid) {
            return false;
        }
        // A rejection is re-checked against the window as it is now, not as
        // it was when first seen: a document window can sit on a non-zero
        // layer for the instant it opens (Preview, behind its Open sheet),
        // and a snapshot cached then kept it unmanaged for good. A cached
        // layer 0 stands -- only a would-be rejection is worth another query,
        // and the answer refreshes the cache.
        if let Some(wsid) = window.info.sys_id
            && !self
                .state
                .windows
                .get_window_server_info(wsid)
                .is_some_and(|info| info.layer == 0)
            && let Some(fresh) = window_server::get_window(wsid)
        {
            self.state.windows.track_window_server_info(fresh);
        }
        let presence = self
            .assigned_space_for_window_id(wid)
            .or_else(|| self.best_space_for_window_id(wid))
            .filter(|space| self.is_space_active(*space));
        let admitted = self.reconcile_native_admission(changes, wid, true, presence);
        if admitted {
            info!(?wid, "window previously turned away now qualifies; admitting it");
        }
        admitted
    }

    /// A command aimed at the focused window acts on the layout engine's
    /// focused window, which only ever tracks admitted windows. When the
    /// window actually in front is one rift does not manage (Premiere's
    /// `AXLayoutArea` main window, a panel rejected by the heuristic), the
    /// engine's record is stale -- the last managed window -- and the
    /// command would hit that instead. Such a command does nothing, and says
    /// so (WL-13, IC-02).
    ///
    /// Focus reported on an admitted window's child (Lightroom's filmstrip)
    /// still stands for the real window, as elsewhere.
    pub(super) fn focused_window_is_unmanaged(
        &mut self,
        changes: &mut Changes,
        command: &LayoutCommand,
    ) -> bool {
        if !targets_focused_window(command) {
            return false;
        }
        // A command aimed at a window rift turned away is the moment to look
        // at it again (WL-02). Admitted now, it takes its place in the layout
        // and the command has done what the user wanted of it.
        let front = self.main_window().map(|front| self.admitted_root_for(front));
        let candidates: Vec<WindowId> = match front {
            Some(front) => vec![front],
            None => self
                .main_window_tracker
                .global_frontmost()
                .map(|pid| {
                    self.state
                        .windows
                        .window_ids_for_pid(pid)
                        .filter(|wid| !self.state.windows.is_admitted(*wid))
                        .collect()
                })
                .unwrap_or_default(),
        };
        for candidate in candidates {
            if self.readmit_rejected_window(changes, candidate) {
                return true;
            }
        }
        let engine_focus = self.layout_manager.layout_engine.focused_window();
        let unmanaged = match self.main_window() {
            Some(front) => !self.state.windows.is_admitted(self.admitted_root_for(front)),
            // No window in front rift can name: only block when the frontmost
            // app is not the one the engine's focus belongs to, so a
            // cold-start fallback for the same app keeps working.
            None => match self.main_window_tracker.global_frontmost() {
                Some(pid) => engine_focus.is_none_or(|wid| wid.pid != pid),
                None => false,
            },
        };
        if unmanaged {
            let front_window = self.main_window();
            info!(?command, front = ?front_window, ?engine_focus, "Ignoring layout command");
            // An app with no actor at all was never taken on, and the app
            // owning the window in front is the one being commanded. Ask for
            // it now rather than wait for it to be activated again: once its
            // windows are discovered the app rules place them, and the next
            // press finds something to act on (WL-11).
            if let Some(pid) = self.main_window_tracker.global_frontmost()
                && !self.app_manager.apps.contains_key(&pid)
                && let Some(wm) = self.communication_manager.wm_sender.as_ref()
            {
                wm.send(crate::actor::wm_controller::WmEvent::AdoptApp(pid));
            }
            // The window in front is worth naming: the usual cause is one
            // rift holds in neither the tiling tree nor the floating set.
            self.fail_command(format!(
                "the focused window is not managed, so the command did nothing \
                 (front={front_window:?}, engine focus={engine_focus:?})"
            ));
        }
        unmanaged
    }

    /// The layout engine keeps its own idea of the focused window, fed only
    /// by `WindowFocused` events. A Dock activation of an app whose window
    /// the window server never names (Premiere) leaves that record on the
    /// previously focused window even though the tracker has moved on, and a
    /// focused-window command then acts on the wrong window. Before such a
    /// command runs, bring the engine's focus in line with the admitted
    /// window that is actually in front.
    pub(super) fn sync_layout_focus_for_command(
        &mut self,
        changes: &mut Changes,
        command: &LayoutCommand,
    ) {
        if !targets_focused_window(command) {
            return;
        }
        let Some(front) = self.main_window() else {
            return;
        };
        let target = self.admitted_root_for(front);
        if !self.state.windows.is_admitted(target)
            || self.layout_manager.layout_engine.focused_window() == Some(target)
        {
            return;
        }
        let Some(space) = self
            .best_space_for_window_id(target)
            .filter(|space| self.is_space_active(*space))
        else {
            return;
        };
        info!(
            ?command,
            ?target,
            "Focused-window command: aligning layout focus with the window in front"
        );
        self.reconcile_layout_event(changes, LayoutEvent::WindowFocused(space, target));
    }
}

/// Layout commands that act on the focused window rather than on the
/// workspace or the tree as a whole.
pub(super) fn targets_focused_window(command: &LayoutCommand) -> bool {
    use LayoutCommand as L;
    matches!(
        command,
        L::MoveNode(_)
            | L::JoinWindow(_)
            | L::ConsumeOrExpelWindow(_)
            | L::UnjoinWindows
            | L::ToggleWindowFloating
            | L::ToggleWindowFloatingWithOptions(_)
            | L::ToggleFullscreen
            | L::ToggleFullscreenWithinGaps
            | L::ResizeWindowGrow(_)
            | L::ResizeWindowShrink(_)
            | L::ResizeWindowBy { .. }
            | L::CenterSelection
            | L::MoveWindowToWorkspace { .. }
            | L::PromoteToMaster
    )
}
