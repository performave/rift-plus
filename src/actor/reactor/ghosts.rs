//! No tile for a window the window server is not drawing (WL-10).
//!
//! A tiled window on a desktop a display is showing that the window server
//! has ordered out leaves an empty slot beside the real windows: a ghost.
//! Spotify closes its window by ordering it out and keeping it; Preview keeps
//! a closed one listed for a minute; Calendar's popovers come back from a
//! display change re-announced on their desktop; DaVinci Resolve left a hidden
//! window on its fullscreen desktop that an arriving display gave a tile
//! elsewhere. Each was once fixed on its own route in, and the next came in by
//! another, so the rule asks nothing about how the window got there, nor where
//! the window server lists it, and runs where every route ends: the arrange.
//!
//! On the fork the rule took the window out of its tree, the way native
//! fullscreen used to. Under upstream's participation it sets the window aside
//! instead (decision 14 of the v0.8.6 sync): the leaf stays, takes no geometry
//! and no focus, and the window is in its own slot again when the window
//! server orders it back in. Spotify's window, reopened from the Dock, comes
//! back where it was rather than at the insertion point.
//!
//! This is the WL-10 part of the plan's `ghosts.rs`; the rest of that group
//! (WL-07, WL-08, WL-11 to WL-13) belongs to the reactor-core port.

use std::time::{Duration, Instant};

use tracing::debug;

use super::{Changes, Reactor};
use crate::actor::app::{WindowId, pid_t};
use crate::common::collections::HashMap;
use crate::layout_engine::LayoutEvent;
use crate::sys::screen::SpaceId;
use crate::sys::window_server::{self, WindowServerId};

/// How long a window back from native fullscreen may stay ordered out before
/// it counts as a ghost. Leaving fullscreen, the window server orders the
/// window out, moves it home and moves the display there, and only then
/// orders it back in (FS-04); the window is back in its slot from the moment
/// it is home, and taking it out again for the second or so until the
/// order-in would only make its neighbours jump twice.
const FULLSCREEN_RETURN_GRACE: Duration = Duration::from_secs(3);

#[derive(Default)]
pub(super) struct Ghosts {
    /// When each window last came back from native fullscreen.
    fullscreen_returns: HashMap<WindowId, Instant>,
}

impl Ghosts {
    pub(super) fn note_fullscreen_return(&mut self, window: WindowId) {
        self.fullscreen_returns.insert(window, crate::sys::trace::now());
    }

    fn returning_from_fullscreen(&mut self, window: WindowId) -> bool {
        let now = crate::sys::trace::now();
        self.fullscreen_returns
            .retain(|_, at| now.duration_since(*at) < FULLSCREEN_RETURN_GRACE);
        self.fullscreen_returns.contains_key(&window)
    }
}

impl Reactor {
    fn may_hold_ghosts(&self) -> bool {
        !(self.is_mission_control_active() || self.is_in_drag() || self.refreshes_blocked())
    }

    /// The window server id of `window` if it is the stuff of a ghost: ordered
    /// out, and not a native tab, whose group orders its hidden members out by
    /// design and whose hand-off owns their departures (WL-09), nor a window
    /// on its way back from native fullscreen.
    fn ghost_server_id(&mut self, window: WindowId) -> Option<WindowServerId> {
        let state = self.state.windows.window(window)?;
        let wsid = state.info.sys_id?;
        if state.info.is_minimized
            || state.info.has_native_tabs
            || window_server::window_ordered_in(wsid) != Some(false)
            || self.ghosts.returning_from_fullscreen(window)
        {
            return None;
        }
        Some(wsid)
    }

    /// Sets aside every ghost on the desktops this arrange is about to lay
    /// out, before it gives them their frames, and lets go of any held one
    /// the window server is drawing again.
    ///
    /// The desktops shown are asked of the window server, not taken from
    /// rift's own view: switching desktops orders the old one's windows out
    /// before rift hears of the switch, and those are not ghosts.
    pub(super) fn hold_ghost_tiles(&mut self, changes: &mut Changes) {
        if !self.may_hold_ghosts() {
            return;
        }
        // An order-in can be lost -- it is dropped while the displays are
        // changing -- so the arrange looks for one as well.
        let drawn_again: Vec<_> = self
            .state
            .windows
            .ghosts()
            .filter_map(|window| {
                let wsid = self.state.windows.window(window)?.info.sys_id?;
                (window_server::window_ordered_in(wsid) == Some(true)).then_some((window, wsid))
            })
            .collect();
        for (window, wsid) in drawn_again {
            self.release_ghost(changes, window, wsid);
        }
        let arranged = self.shown_desktops(|space| changes.for_space(space).presentation.is_some());
        self.hold_ghosts_on(changes, arranged, |_| true);
    }

    /// The same rule for one app's windows, after its inventory: an
    /// inventory that leaves a hidden window out changes nothing in the
    /// layout, so no arrange would follow to look at it.
    pub(super) fn hold_ghost_tiles_of(&mut self, changes: &mut Changes, pid: pid_t) {
        if !self.may_hold_ghosts() {
            return;
        }
        let shown = self.shown_desktops(|_| true);
        self.hold_ghosts_on(changes, shown, |window| window.pid == pid);
    }

    fn shown_desktops(&self, include: impl Fn(SpaceId) -> bool) -> Vec<SpaceId> {
        self.space_state
            .screens
            .iter()
            .filter_map(|screen| screen.space)
            .filter(|space| self.is_space_active(*space) && include(*space))
            .collect()
    }

    fn hold_ghosts_on(
        &mut self,
        changes: &mut Changes,
        spaces: Vec<SpaceId>,
        only: impl Fn(WindowId) -> bool,
    ) {
        let mut shown: Option<Vec<SpaceId>> = None;
        let mut ghosts = Vec::new();
        for space in spaces {
            let tiled = self.layout_manager.layout_engine.tiled_windows_at(space);
            if tiled.is_empty()
                || !window_server::space_is_user(space.get())
                || !shown.get_or_insert_with(window_server::visible_spaces).contains(&space)
            {
                continue;
            }
            for window in tiled.into_iter().filter(|window| only(*window)) {
                if let Some(wsid) = self.ghost_server_id(window) {
                    ghosts.push((window, wsid, space));
                }
            }
        }
        for (window, wsid, space) in ghosts {
            if !self.state.windows.hold_as_ghost(window) {
                continue;
            }
            debug!(
                ?window,
                ?wsid,
                space = space.get(),
                "Tiled window the window server is not drawing; setting it aside"
            );
            crate::sys::trace::act("hidden_tile_suspended", &(window.idx.get(), space.get()));
            self.state.windows.mark_window_hidden(wsid);
            self.reconcile_layout_event(changes, LayoutEvent::WindowSuspended(window));
        }
    }

    /// The window server has ordered `wsid` in. A ghost it belongs to is back
    /// in its slot.
    pub(super) fn release_ordered_in_ghost(&mut self, changes: &mut Changes, wsid: WindowServerId) {
        if let Some(window) = self.state.windows.tracked_window_id(wsid)
            && self.state.windows.is_held_as_ghost(window)
        {
            self.release_ghost(changes, window, wsid);
        }
    }

    fn release_ghost(&mut self, changes: &mut Changes, window: WindowId, wsid: WindowServerId) {
        if !self.state.windows.release_ghost(window) {
            return;
        }
        crate::sys::trace::act("hidden_tile_resumed", &window.idx.get());
        self.state.windows.mark_window_visible(wsid);
        let owner = self.assigned_space_for_window_id(window);
        // Where the window is now is the window server's to say, not the
        // active spaces'. Switching desktops orders the arriving desktop's
        // windows in about 30 ms before rift hears that the display changed,
        // so the desktop being left still counts as shown (FS-05); a window
        // ordered in on another desktop than the one whose tree holds it is
        // not coming back to that tree, and is moved the way any window the
        // window server reports on another desktop is.
        if let Some(now) = window_server::window_space(wsid)
            && owner.is_some_and(|owner| owner != now)
            && window_server::space_is_user(now.get())
        {
            self.reassign_window_to_authoritative_space(changes, window, now, false);
            return;
        }
        self.reconcile_window_membership(changes, window, owner);
        if let Some(owner) = owner {
            changes.arrange(Some(owner), super::Presentation::Animated);
        }
    }
}
