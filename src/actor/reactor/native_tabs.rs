use std::time::{Duration, Instant};

use objc2_core_foundation::CGRect;
use tracing::debug;

use super::{Reactor, WindowId, WindowInfo, WindowState};
use crate::sys::window_server;
use crate::sys::window_server::WindowServerId;

fn same_tab_frame(a: CGRect, b: CGRect) -> bool {
    (a.origin.x - b.origin.x).abs() <= 1.0
        && (a.origin.y - b.origin.y).abs() <= 1.0
        && (a.size.width - b.size.width).abs() <= 1.0
        && (a.size.height - b.size.height).abs() <= 1.0
}

/// How far apart the two halves of a tab switch may be heard: the tab shown
/// ordered out, the tab chosen named by discovery. They arrive in the same
/// millisecond or two, and discovery of a tab rift has never seen takes a few
/// more. Long enough for that, short enough that a window closed and a sibling
/// opened later is not taken for a switch.
const TAB_SWITCH_WINDOW: Duration = Duration::from_secs(1);

/// The fork's window-server reading of a tab switch (decision 15 of the
/// v0.8.6 sync): a window of an app stops being drawn, and within a moment
/// another window of the same app is found at the same frame. Upstream's
/// hand-off asks for AX tab evidence, which some apps never give
/// (`AXTabGroup` is missing from their windows); this is the fallback for
/// them, and the one place to remove once the evidence covers them.
#[derive(Default)]
pub(super) struct NativeTabs {
    /// Windows that were on screen, tiled or floating, when the window server
    /// ordered them out, with the frame they had and when.
    departures: Vec<(WindowId, CGRect, Instant)>,
}

impl Reactor {
    /// The window server has ordered `wsid` out. A window of the layout's
    /// leaving like this may be a tab whose sibling is about to be named in
    /// its place.
    pub(super) fn note_native_tab_departure(&mut self, wsid: WindowServerId) {
        let now = crate::sys::trace::now();
        self.native_tabs
            .departures
            .retain(|(_, _, at)| now.saturating_duration_since(*at) < TAB_SWITCH_WINDOW);
        let Some(window) = self.state.windows.tracked_window_id(wsid) else {
            return;
        };
        let engine = &self.layout_manager.layout_engine;
        if !self.state.windows.is_admitted(window)
            || (engine.space_with_window(window).is_none() && !engine.is_window_floating(window))
        {
            return;
        }
        let Some(state) = self.state.windows.window(window) else {
            return;
        };
        let frame = window_server::live_window_frame(wsid).unwrap_or(state.frame_monotonic);
        self.native_tabs.departures.retain(|(left, ..)| *left != window);
        self.native_tabs.departures.push((window, frame, now));
    }

    /// Whether `old` and the window described by `incoming` are two tabs of
    /// one group: AX says so, or the window server saw `old` leave from the
    /// incoming window's frame a moment ago.
    fn native_tab_evidence(
        &self,
        old: WindowId,
        old_info: &WindowInfo,
        incoming: &WindowInfo,
    ) -> bool {
        if old_info.has_native_tabs || incoming.has_native_tabs {
            return true;
        }
        let now = crate::sys::trace::now();
        self.native_tabs.departures.iter().any(|(left, frame, at)| {
            *left == old
                && now.saturating_duration_since(*at) < TAB_SWITCH_WINDOW
                && same_tab_frame(*frame, incoming.frame)
        })
    }
}

impl Reactor {
    /// Native tabs have distinct WindowServer IDs but occupy the same frame.
    /// Require AX tab evidence and one outgoing predecessor; same PID alone
    /// would incorrectly combine independent windows or separate tab groups.
    pub(super) fn replace_native_tab(&mut self, incoming: WindowId, info: &mut WindowInfo) {
        if !info.is_standard || info.is_minimized || info.sys_id.is_none() {
            return;
        }
        if self.layout_manager.layout_engine.space_with_window(incoming).is_some() {
            return;
        }
        let native_frame = std::cell::OnceCell::<Option<CGRect>>::new();
        let candidates: Vec<_> = self
            .state
            .windows
            .window_ids_for_pid(incoming.pid)
            .filter(|old| *old != incoming)
            .filter_map(|old| {
                let window = self.state.windows.window(old)?;
                let wsid = window.info.sys_id?;
                let engine = &self.layout_manager.layout_engine;
                // A floating group hands over its float as a tiled one hands
                // over its leaf.
                let space = engine.space_with_window(old).or_else(|| {
                    engine
                        .is_window_floating(old)
                        .then(|| self.assigned_space_for_window_id(old))
                        .flatten()
                })?;
                if Some(wsid) == info.sys_id
                    || !self.is_space_active(space)
                    || self.window_in_non_active_workspace(space, old)
                    || !self.native_tab_evidence(old, &window.info, info)
                    || !(same_tab_frame(window.frame_monotonic, info.frame)
                        || native_frame
                            .get_or_init(|| {
                                #[cfg(not(test))]
                                {
                                    info.sys_id
                                        .and_then(window_server::get_window)
                                        .map(|window| window.frame)
                                }
                                #[cfg(test)]
                                {
                                    None
                                }
                            })
                            .is_some_and(|frame| same_tab_frame(window.frame_monotonic, frame)))
                    // Not on screen any more: ordered out, or gone altogether --
                    // AppKit tears down a deselected tab's window-server window
                    // in the guest, which then answers neither way. Requiring
                    // "ordered out" left the newcomer untiled and the old slot
                    // standing empty (window-lifecycle's tab cases), where
                    // 0.5.10-plus.9 swapped it in.
                    || !(window_server::window_ordered_in(wsid) != Some(true)
                        // AppKit can announce the incoming tab before ordering
                        // out the focused tab. Do not tile it provisionally.
                        || (info.has_native_tabs
                            && self.layout_manager.layout_engine.focused_window() == Some(old)))
                {
                    return None;
                }
                Some((old, window.frame_monotonic, window.manage_override, wsid))
            })
            .collect();
        let [(old, frame, manage_override, old_wsid)] = candidates.as_slice() else {
            return;
        };
        let (old, frame, manage_override, old_wsid) = (*old, *frame, *manage_override, *old_wsid);
        info.frame = frame;
        let mut replacement = WindowState::from(info.clone());
        replacement.manage_override = manage_override;
        self.state.windows.insert_window(incoming, replacement);
        self.state.windows.replace_window_identity(old, incoming);
        self.replace_window_identity(old, incoming, Some(old_wsid));
        debug!(?old, ?incoming, "Replaced native tab in existing layout slot");
        // The fork's act for a tab switch, in its shape: the tab left, the one
        // brought forward, how the slot was handed over, and whether the old
        // tab floated (TR-04). Upstream's hand-off always swaps in.
        let floating = self.layout_manager.layout_engine.is_window_floating(incoming);
        crate::sys::trace::act(
            "native_tab",
            &(old.idx.get(), incoming.idx.get(), "swapped in", floating),
        );
    }

    /// Keep the old slot until the coalesced AX inventory can identify the new
    /// tab. A failed/empty native match takes the normal window-close path, and
    /// a successful inventory without a matching tab retires the old slot normally.
    pub(super) fn retain_native_tab_slot_on_departure(&mut self, old: WindowId) -> bool {
        let Some(window) = self.state.windows.window(old) else {
            return false;
        };
        let Some(space) = self.layout_manager.layout_engine.space_with_window(old) else {
            return false;
        };
        if self.state.windows.is_claimed(old)
            || !self.is_space_active(space)
            || self.window_in_non_active_workspace(space, old)
        {
            return false;
        }
        #[cfg(not(test))]
        let successor = window_server::key_focused_window(space).and_then(|native| {
            let frame = window_server::get_window(WindowServerId::new(native.idx.get()))?.frame;
            Some((native, frame))
        });
        #[cfg(test)]
        let successor = self.native_tab_successor;
        let Some((native, frame)) = successor else { return false };
        if native.pid != old.pid || native == old || !same_tab_frame(window.frame_monotonic, frame)
        {
            return false;
        }
        let wsid = window.info.sys_id;
        if let Some(wsid) = wsid {
            if wsid.as_u32() == native.idx.get() {
                return false;
            }
            self.state.windows.mark_window_hidden(wsid);
        }
        self.request_window_inventory(old.pid);
        debug!(?old, ?native, "Retaining native tab slot until AX inventory");
        crate::sys::trace::act(
            "native_tab",
            &(old.idx.get(), native.idx.get(), "held for discovery"),
        );
        true
    }
}
