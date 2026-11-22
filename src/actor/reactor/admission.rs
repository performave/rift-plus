//! The fork's admission rules, on top of upstream's centralised admission
//! (PR 702): a rejected window judged again when it matters (WL-02), and a
//! focused-window command that would act on the wrong window refused
//! instead (WL-13, IC-02).

use tracing::info;

use super::{Changes, Reactor};
use crate::actor::app::WindowId;
use crate::sys::window_server;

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
}
