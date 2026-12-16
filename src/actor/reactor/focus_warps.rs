//! Where the pointer goes when focus moves, and where focus goes when rift is
//! the one to decide (FO-01 to FO-12, FO-14).
//!
//! Upstream moves the pointer only for focus changes rift makes itself, as
//! part of the raise it sends. The fork follows every change of the window in
//! front -- cmd-tab, a Dock click, an app raising its own window -- because a
//! pointer left on the window being left is where focus follows mouse takes
//! focus straight back from. The exceptions are the ones the pointer itself
//! explains: a click it just made, a pointer already inside the window, a
//! drag. Everything here runs between `dispatch` and `finish`, on the focus
//! change `handle_event_inner` sees, and speaks through `Changes`.

use std::time::{Duration, Instant};

use objc2_core_foundation::CGRect;
use tracing::{debug, info};

use super::{Changes, Reactor};
use crate::actor::app::{WindowId, pid_t};
use crate::actor::raise_manager::{self, RaiseRequest};
use crate::common::collections::HashMap;
use crate::layout_engine::{self as layout, LayoutEvent};
use crate::sys::geometry::CGRectExt;
use crate::sys::screen::SpaceId;
use crate::sys::window_server::{self, WindowServerId};

/// How long after a click a focus change is still taken to be its
/// consequence: the app activates on mouse-down, and the reports of it reach
/// rift up to a few hundred milliseconds later.
const CLICK_FOCUS_GRACE: Duration = Duration::from_millis(500);
/// How long a warp owed to a not-yet-discovered window stays owed. Discovery
/// follows the focus report within milliseconds; a second is generous, and
/// short enough that a window turning up much later cannot yank the pointer.
const PENDING_FOCUS_WARP_TTL: Duration = Duration::from_secs(1);
const FOCUS_HISTORY_LEN: usize = 32;
/// How long macOS's own activation on arriving at a desktop is answered by
/// raising the window sent there (`retake_focus_for_sent_window`).
const SENT_WINDOW_RETAKE: Duration = Duration::from_millis(500);

#[derive(Default)]
pub(super) struct FocusWarps {
    /// When the mouse button last came up. A focus change that follows a
    /// click is the pointer's doing; the pointer is not moved for it.
    pub(super) last_mouse_up: Option<Instant>,
    /// The window that had focus when focus went somewhere rift cannot name
    /// a window for -- a status-item popover, a menu, a windowless app. Focus
    /// coming straight back to it is the user finishing with that, not
    /// choosing the window again, and does not move the pointer.
    focus_left_from: Option<WindowId>,
    /// A warp owed to a window that had focus before rift knew it existed. A
    /// freshly opened window is reported focused a few milliseconds before
    /// its discovery lands -- a PDF opened from Finder into Preview -- and
    /// there is no frame to aim at yet. Paid once the window is known, if it
    /// still has focus; dropped after `PENDING_FOCUS_WARP_TTL`.
    pending_focus_warp: Option<(WindowId, Instant)>,
    /// Windows that have had focus, across every app and display, most recent
    /// first. What focus goes back to when an app is left in front with its
    /// last window closed.
    focus_history: Vec<WindowId>,
    /// The window last sent to each desktop nobody was looking at, to be
    /// focused when the user next arrives there. macOS focuses whatever was
    /// frontmost on a desktop when it was last shown, and a window sent there
    /// in the meantime never was: send Claude to the desktop where Zen was
    /// last in use, follow it, and Zen comes forward over it. Sending a
    /// window somewhere makes it the thing most recently put there, so it is
    /// what arriving should show. See `focus_window_sent_to_arrived_space`.
    pub(super) sent_to_space: HashMap<SpaceId, WindowId>,
    /// A switch rift just made to a desktop with a window sent to it, and
    /// when. macOS brings forward whichever app was last in front on a
    /// desktop about 30ms after arriving, well before the switch is reported;
    /// the report then sets off an inventory of every app, and a focus asked
    /// for after it waits behind that app's share. Answering macOS's
    /// activation directly takes the window back while the desktop is still
    /// appearing, instead of 200ms later. See `retake_focus_for_sent_window`.
    pub(super) arriving_with_sent_window: Option<(SpaceId, WindowId, Instant)>,
}

impl Reactor {
    /// The fork's reaction to the window in front changing, run once
    /// `dispatch` has settled the model and before `finish` commits it.
    pub(super) fn follow_focus_change(
        &mut self,
        changes: &mut Changes,
        previously_focused: Option<WindowId>,
        previously_focused_was_known: bool,
        was_mouse_up: bool,
    ) {
        let focused = self.main_window();
        if focused != previously_focused {
            match focused {
                Some(focused) => {
                    let memory = &mut self.focus_warps;
                    memory.focus_history.retain(|window| *window != focused);
                    memory.focus_history.insert(0, focused);
                    memory.focus_history.truncate(FOCUS_HISTORY_LEN);
                    let returning =
                        previously_focused.is_none() && memory.focus_left_from == Some(focused);
                    memory.focus_left_from = None;
                    if !returning {
                        self.follow_focus_with_mouse(changes, focused);
                    }
                    // A window the user brings to the front that rift turned
                    // away is looked at again: what disqualified it may have
                    // been the state it opened in (WL-02).
                    self.readmit_rejected_window(changes, focused);
                }
                None => self.focus_warps.focus_left_from = previously_focused,
            }
        } else if was_mouse_up && let Some(focused) = focused {
            self.follow_dock_click_with_mouse(changes, focused);
        }
        self.pay_pending_focus_warp(changes, focused);
        if previously_focused_was_known
            && let Some(closed) = previously_focused
            && !self.state.windows.contains_window(closed)
        {
            self.hand_focus_back_after_last_window(changes, closed);
        }
    }

    fn follows_no_focus_now(&self) -> bool {
        self.suppress_auto_workspace_switch_until_input
            || self.is_mission_control_active()
            || self.is_in_drag()
    }

    fn follow_focus_with_mouse(&mut self, changes: &mut Changes, window: WindowId) {
        // The window server can report focus on a child window -- Lightroom's
        // filmstrip, a sheet -- which is not what the user sees as "the
        // window". Aim at the app's admitted top-level window around it.
        let window = self.admitted_root_for(window);
        // A window rift has not discovered yet did not exist when the last
        // click landed, so that click cannot have been aimed at it: the click
        // grace is for clicks into a window, onto a menu bar, off a popover,
        // all of which focus something already there. Double-clicking a PDF
        // in Finder opens Preview's window elsewhere, often inside the grace
        // -- it warped only when Preview took longer than half a second. The
        // button still being down is another matter (a file dragged onto an
        // app), and a pointer already inside the window is checked once it is
        // placed.
        let unknown = self.state.windows.window(window).is_none();
        let allowed = if unknown {
            self.mouse_follows_focus_permitted_for_app(window)
                && crate::sys::event::get_mouse_state() != Some(crate::sys::event::MouseState::Down)
        } else {
            self.mouse_follows_focus_allowed_for(window)
        };
        if !allowed || self.follows_no_focus_now() {
            return;
        }
        if self.workspace_switch_manager.pending_workspace_switch_origin.is_some() {
            // The workspace is still being unparked: aim once it is laid out.
            changes.focus_warp = Some(window);
            return;
        }
        if unknown {
            self.focus_warps.pending_focus_warp = Some((window, crate::sys::trace::now()));
            return;
        }
        self.focus_warps.pending_focus_warp = None;
        if let Some(center) = self.window_center_on_known_screen(window) {
            changes.mouse_warp = Some(center);
        }
    }

    /// Closing an app's last window leaves the app in front with nothing to
    /// show -- Preview after its PDF is closed -- and macOS moves focus
    /// nowhere, so the keyboard talks to an empty app and the pointer stays
    /// put. Focus goes back to the window used before instead, as if the app
    /// had quit (FO-08). Only for a window that is gone: hiding, minimising
    /// and leaving fullscreen keep the window, and an app with a window left
    /// is given focus on it by macOS.
    fn hand_focus_back_after_last_window(&mut self, changes: &mut Changes, closed: WindowId) {
        self.focus_warps.focus_history.retain(|window| *window != closed);
        if self.main_window_tracker.global_frontmost() != Some(closed.pid)
            || self.is_mission_control_active()
            || self.is_in_drag()
        {
            return;
        }
        let app_has_a_window_left = self.state.windows.iter_windows().any(|(window, state)| {
            window.pid == closed.pid && state.is_admitted() && !state.info.is_minimized
        });
        if app_has_a_window_left {
            return;
        }
        let Some((target, space)) = self.focus_warps.focus_history.iter().find_map(|&window| {
            let state = self.state.windows.window(window)?;
            if window.pid == closed.pid
                || !self.state.windows.is_admitted(window)
                || state.info.is_minimized
                || self.state.windows.is_temporarily_unavailable(window)
            {
                return None;
            }
            let wsid = state.info.sys_id?;
            if !self.state.windows.is_window_visible(wsid) {
                return None;
            }
            let space = self.best_space_for_window_id(window)?;
            self.is_space_active(space).then_some((window, space))
        }) else {
            return;
        };
        info!(
            ?closed,
            ?target,
            "last window closed; focus goes back to the one before"
        );
        self.reconcile_layout_event(changes, LayoutEvent::WindowFocused(space, target));
        self.stage_focus(changes, target);
        // Rift moved focus, not the pointer, so the click that closed the
        // window does not hold the pointer back the way a click that focused
        // something would. Aimed after arrange: the closed window's tile is
        // given back to its neighbours.
        if self.mouse_follows_focus_permitted_for_app(target) {
            changes.post_arrange_focus_warp = Some(target);
        }
    }

    /// See `pending_focus_warp`. Whether the pointer may move was decided
    /// when focus arrived -- deciding it now would count the time discovery
    /// took against the click grace -- so only what can have changed since
    /// is asked again.
    fn pay_pending_focus_warp(&mut self, changes: &mut Changes, focused: Option<WindowId>) {
        let Some((window, since)) = self.focus_warps.pending_focus_warp else {
            return;
        };
        if focused != Some(window)
            || crate::sys::trace::now().saturating_duration_since(since) > PENDING_FOCUS_WARP_TTL
        {
            self.focus_warps.pending_focus_warp = None;
            return;
        }
        if self.state.windows.window(window).is_none() {
            return;
        }
        self.focus_warps.pending_focus_warp = None;
        // Only a window rift took on: an app's helper and transient windows
        // are discovered the same way, and are nowhere to put the pointer.
        if !self.state.windows.is_admitted(window)
            || self.is_mission_control_active()
            || self.is_in_drag()
        {
            return;
        }
        // A window this new is still where the app opened it; arrange is
        // about to place it.
        changes.post_arrange_focus_warp = Some(window);
    }

    /// A click on the Dock tile of the app that is already in front changes
    /// no focus, so nothing above moves the pointer -- but it is the same
    /// request every other Dock click makes: take me to that window (FO-11).
    ///
    /// Only the left button, and only an application's tile. The right
    /// button opens a menu, a stack or the Trash opens a fan, and both are
    /// places the pointer has to stay.
    fn follow_dock_click_with_mouse(&mut self, changes: &mut Changes, window: WindowId) {
        if !crate::sys::event::last_mouse_up_was_left() {
            return;
        }
        let Ok(cursor) = window_server::current_cursor_location() else {
            return;
        };
        // The cheap question first: the Dock is asked about a tile only for a
        // click that landed on it.
        if !window_server::point_is_on_dock(cursor) {
            return;
        }
        let Some(tile) = crate::sys::axuielement::dock_application_tile_at(cursor) else {
            return;
        };
        // Any other app's tile is about to activate that app, and the focus
        // change it makes carries the pointer over on its own.
        let front = self
            .app_manager
            .apps
            .get(&window.pid)
            .and_then(|app| app.info.localized_name.as_deref());
        if front != Some(tile.as_str()) {
            return;
        }
        self.follow_focus_with_mouse(changes, window);
    }

    /// Whether the pointer is what changed focus: the button is down, or
    /// only just came up. Clicking into a window, clicking the menu bar of
    /// another display (which activates the app shown there), dismissing a
    /// status-item popover -- the pointer is where the user put it, and
    /// moving it to the centre of whatever became frontmost is never what
    /// they meant.
    ///
    /// Unless a key was pressed after that click. Select a paragraph with a
    /// triple-click and cmd-tab straight to the other app: the focus change
    /// lands well inside the grace, but the keyboard made it, and the click
    /// only happened to be recent. Every pointer interaction above ends with
    /// a release and no key, so the key is what tells them apart.
    fn focus_change_is_pointer_driven(&self) -> bool {
        crate::sys::event::get_mouse_state() == Some(crate::sys::event::MouseState::Down)
            || (self.focus_warps.last_mouse_up.is_some_and(|at| {
                crate::sys::trace::now().saturating_duration_since(at) < CLICK_FOCUS_GRACE
            }) && !crate::sys::event::key_pressed_since_mouse_up())
    }

    /// yabai skips the warp when the pointer already sits inside the window
    /// being focused (window_manager_center_mouse). Focusing something you
    /// are already hovering should not move your hand, and it matters most
    /// when stepping through a stack: every window there has the same frame,
    /// so each step would otherwise yank the cursor back to the middle.
    fn pointer_is_inside(&self, wid: WindowId) -> bool {
        self.live_frame_for(wid).is_some_and(|frame| {
            window_server::current_cursor_location().is_ok_and(|cursor| frame.contains(cursor))
        })
    }

    /// A click on a Dock tile is the one click that means the opposite of
    /// both gates above: the pointer is on the Dock, the window it summons is
    /// somewhere else entirely, and arriving there is the whole of the
    /// request. So this click, alone among clicks, still warps -- and so does
    /// a Dock click onto a window the auto-hidden Dock happens to sit over.
    ///
    /// Only once the button is up. Dragging a file onto a tile activates the
    /// app too, and yanking the pointer off the Dock mid-drag would drop the
    /// file somewhere the user never aimed at.
    fn click_landed_on_the_dock(&self) -> bool {
        crate::sys::event::get_mouse_state() != Some(crate::sys::event::MouseState::Down)
            && window_server::pointer_is_over_dock()
    }

    /// Whether focus arriving on `wid` may take the pointer along, by the
    /// setting, the per-app opt-out and where the pointer already is.
    pub(super) fn mouse_follows_focus_allowed_for(&self, wid: WindowId) -> bool {
        if !self.mouse_follows_focus_permitted_for_app(wid) {
            return false;
        }
        // Both of these say the same thing: the pointer is already where the
        // user put it, so leave it there.
        !((self.focus_change_is_pointer_driven() || self.pointer_is_inside(wid))
            && !self.click_landed_on_the_dock())
    }

    /// The setting and the per-app opt-out alone, without asking where the
    /// pointer is (FO-12). For a warp that follows a window the user just
    /// moved: the pointer was inside it a moment ago by definition, which is
    /// no reason not to follow it to where it went.
    pub(super) fn mouse_follows_focus_permitted_for_app(&self, wid: WindowId) -> bool {
        if !self.config.settings.mouse_follows_focus {
            return false;
        }
        let blacklist = &self.config.settings.mouse_follows_focus_blacklist;
        if blacklist.is_empty() {
            return true;
        }
        let Some(bundle_id) = self
            .app_manager
            .apps
            .get(&wid.pid)
            .and_then(|app| app.info.bundle_id.as_deref())
        else {
            return true;
        };
        !blacklist.iter().any(|blocked| blocked == bundle_id)
    }

    /// The window's frame as the window server has it, falling back to
    /// rift's own record. Some apps (Lightroom) never report their main
    /// window moving over accessibility, so the record goes stale; anything
    /// aimed at the window -- the pointer, above all -- must use the truth.
    pub(super) fn live_frame_for(&self, wid: WindowId) -> Option<CGRect> {
        let window = self.state.windows.window(wid)?;
        Some(
            window
                .info
                .sys_id
                .and_then(window_server::live_window_frame)
                .unwrap_or(window.frame_monotonic),
        )
    }

    /// The window `wid` stands for: itself when it is an admitted top-level
    /// window, otherwise the admitted window the window server names as its
    /// parent. A tracked child with no such parent falls back to the same
    /// app's admitted root window whose frame contains it (or, failing that,
    /// the largest one) (FO-14).
    pub(super) fn admitted_root_for(&self, wid: WindowId) -> WindowId {
        let Some(window) = self.state.windows.window(wid) else {
            // A window rift has never seen gets the window server's answer
            // and nothing more. Cra keeps key focus on a bar attached to its
            // browser window, a child it never lists through AX: the server
            // named the bar every time, the bar passed through unmapped, and
            // every focused-window command found nothing managed in front.
            // Focus only ever names such a window by its server id, which is
            // its `idx`. A top-level window has no parent, so it still passes
            // through and is judged once discovered (FO-15).
            return self
                .admitted_server_ancestor(wid, WindowServerId::new(wid.idx.get()))
                .unwrap_or(wid);
        };
        if self.state.windows.is_admitted(wid) {
            return wid;
        }
        // The frame guesses are only for windows that can actually BE a
        // child: tracked, and not themselves a root standard window
        // (Lightroom's filmstrip panel). A top-level window that merely is
        // not admitted yet (Preview's second document, rejected at birth on a
        // transient layer) passes through unmapped, and so does a window rift
        // has never seen, above. Guessing for those glued focus, and every
        // focused-window command, onto an arbitrary admitted sibling -- sa+T
        // on the fresh document toggled the previous one -- and poisoned the
        // readmission path's candidate, so the real window was never judged
        // again either (FO-15).
        if window.info.is_root && window.info.is_standard {
            return wid;
        }
        // The window server knows the parent outright; frames only guess. A
        // child sits inside every window stacked on the same frame, and a
        // stack of one app's documents is exactly that: focus in one Excel
        // workbook's Find panel was credited to whichever sibling iterated
        // first, so returning to the display raised the wrong workbook.
        if let Some(parent) =
            window.info.sys_id.and_then(|wsid| self.admitted_server_ancestor(wid, wsid))
        {
            return parent;
        }
        let child = self.live_frame_for(wid);
        let mut candidates: Vec<(WindowId, CGRect)> = self
            .state
            .windows
            .iter_windows()
            .filter(|(other, _)| {
                other.pid == wid.pid && *other != wid && self.state.windows.is_admitted(*other)
            })
            .filter_map(|(other, _)| self.live_frame_for(other).map(|frame| (other, frame)))
            .collect();
        if let Some(child) = child
            && let Some((parent, _)) =
                candidates.iter().find(|(_, frame)| frame.contains(child.mid()))
        {
            return *parent;
        }
        candidates.sort_by(|(_, a), (_, b)| {
            (b.size.width * b.size.height).total_cmp(&(a.size.width * a.size.height))
        });
        candidates.first().map(|(parent, _)| *parent).unwrap_or(wid)
    }

    /// The first admitted window up the window server's parent chain from
    /// `wsid`, through at most four ancestors rift tracks for `wid`'s app.
    fn admitted_server_ancestor(&self, wid: WindowId, wsid: WindowServerId) -> Option<WindowId> {
        let mut current = wsid;
        for _ in 0..4 {
            let parent_wsid = window_server::window_parent(current)?;
            let parent = self
                .state
                .windows
                .tracked_window_id(parent_wsid)
                .filter(|parent| parent.pid == wid.pid)?;
            if self.state.windows.is_admitted(parent) {
                return Some(parent);
            }
            current = parent_wsid;
        }
        None
    }

    /// The space each display shows, keyed by display uuid.
    pub(super) fn spaces_by_display(&self) -> HashMap<String, SpaceId> {
        self.space_state
            .screens
            .iter()
            .filter_map(|screen| Some((screen.display_uuid_owned()?, screen.space?)))
            .collect()
    }

    /// What a space switch the snapshot just accepted owes focus and the
    /// pointer, measured against the spaces the displays showed before it.
    pub(super) fn follow_space_switch(
        &mut self,
        changes: &mut Changes,
        before: &HashMap<String, SpaceId>,
    ) {
        self.follow_space_switch_across_displays(changes, before);
        self.focus_window_sent_to_arrived_space(changes, before);
    }

    /// A space switch that lands on another display moves nothing the
    /// pointer could follow. macOS activates a window on the new space only
    /// when the switch is on the active display, and that activation is what
    /// `mouse_follows_focus` follows. `switch-to-space` aimed at a space of
    /// the other display, or `move-window-to-space --follow`, switches a
    /// display the pointer is not on, so nothing was activated and the
    /// pointer stayed behind (FO-02). Finish the switch the way one on the
    /// active display ends: focus the window last used on the new space,
    /// which pulls the pointer to it like any focus does, or, when the space
    /// has nothing rift knows of, focus its desktop and put the pointer in
    /// the middle of the display.
    ///
    /// Only for a switch, as opposed to a display coming or going or a wake
    /// replaying the topology: exactly one display changed its space and the
    /// rest kept theirs. And only when neither the pointer nor the key window
    /// is on that display -- otherwise the pointer is there already, or
    /// macOS's own activation is on its way and will be followed as usual.
    fn follow_space_switch_across_displays(
        &mut self,
        changes: &mut Changes,
        before: &HashMap<String, SpaceId>,
    ) {
        if !self.config.settings.mouse_follows_focus || self.follows_no_focus_now() {
            return;
        }
        let mut switched = self.space_state.screens.iter().filter_map(|screen| {
            let space = screen.space?;
            let previous = *before.get(screen.display_uuid_opt()?)?;
            (previous != space).then_some((previous, space, screen.frame))
        });
        let (Some((previous, space, frame)), None) = (switched.next(), switched.next()) else {
            return;
        };
        if window_server::current_cursor_location().is_ok_and(|point| frame.contains(point)) {
            return;
        }
        // A key window rift cannot place yet is not the same as no key window
        // at all, and collapsing the two is what let this carry the user away
        // from an app they had just activated (FO-01). The window server
        // reports focus the moment an app comes forward; the window's own
        // record arrives with the next inventory, tens of milliseconds later.
        // In that gap `best_space_for_window_id` has no answer -- which is
        // precisely the "macOS's own activation is on its way" case above,
        // not a licence to go somewhere else. Clicking a Dock tile for an app
        // whose window lives on another desktop hits this every time macOS
        // wins that race: the pointer is on the Dock, outside the arriving
        // display's frame, so the check before this one does not hold it back
        // either.
        if let Some(key_window) = self.main_window() {
            let Some(key_window_space) = self.best_space_for_window_id(key_window) else {
                return;
            };
            if key_window_space == space || key_window_space == previous {
                return;
            }
        }
        self.arrive_on_space(changes, space, frame, None);
    }

    /// Focuses the window sent to a desktop that has just come into view
    /// (FO-04). The report of a switch comes after macOS has already
    /// activated its own pick, so focusing here is the last word rather than
    /// a race with it.
    ///
    /// Only the window as it was sent: if it has since been moved on,
    /// closed, or taken off the layout, macOS's choice stands. And a desktop
    /// that comes into view is done with either way, so a later visit, after
    /// the user has been working there, is left alone.
    fn focus_window_sent_to_arrived_space(
        &mut self,
        changes: &mut Changes,
        before: &HashMap<String, SpaceId>,
    ) {
        if self.focus_warps.sent_to_space.is_empty()
            || self.is_mission_control_active()
            || self.is_in_drag()
        {
            return;
        }
        let arrived: Vec<SpaceId> = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| {
                let space = screen.space?;
                (!before.values().any(|&shown| shown == space)).then_some(space)
            })
            .collect();
        for space in arrived {
            if self
                .focus_warps
                .arriving_with_sent_window
                .is_some_and(|(arriving, ..)| arriving == space)
            {
                self.focus_warps.arriving_with_sent_window = None;
            }
            let Some(wid) = self.focus_warps.sent_to_space.remove(&space) else {
                continue;
            };
            if self.visible_focus_candidate_in_active_workspace(space, Some(wid)) != Some(wid) {
                continue;
            }
            debug!(
                ?wid,
                space = space.get(),
                "Focusing the window sent to this desktop"
            );
            crate::sys::trace::act("focus_sent_window", &(space.get(), wid));
            self.focus_arrived_window(changes, wid);
        }
    }

    /// Remembers a switch rift has just made toward a desktop holding a sent
    /// window, so macOS's activation on arrival can be answered at once.
    pub(super) fn note_switch_toward_sent_window(
        &mut self,
        space: SpaceId,
        switch: &crate::sys::space_switch::SpaceSwitch,
    ) {
        if !matches!(switch, crate::sys::space_switch::SpaceSwitch::Issued) {
            return;
        }
        if let Some(&wid) = self.focus_warps.sent_to_space.get(&space) {
            self.focus_warps.arriving_with_sent_window =
                Some((space, wid, crate::sys::trace::now()));
        }
    }

    /// macOS has brought another app forward just after rift switched to a
    /// desktop with a window sent to it: raise that window straight away.
    ///
    /// Straight to the raise manager, past the layout's focus. That path
    /// only focuses a window it has seen become visible on a desktop it
    /// knows is shown, and neither is reported yet -- asking earlier, at the
    /// switch itself, was dropped for exactly that and left the other app in
    /// front. Nor does the switch alone do: macOS's activation comes after it
    /// and would win. The report's own focus still follows, as the fallback
    /// if this raise does not take.
    pub(super) fn retake_focus_for_sent_window(&mut self, activated: pid_t) {
        let Some((space, wid, at)) = self.focus_warps.arriving_with_sent_window else {
            return;
        };
        if crate::sys::trace::now().saturating_duration_since(at) > SENT_WINDOW_RETAKE {
            self.focus_warps.arriving_with_sent_window = None;
            return;
        }
        if activated == wid.pid
            || self.is_mission_control_active()
            || self.is_in_drag()
            || self.best_space_for_window_id(wid) != Some(space)
        {
            return;
        }
        let mut app_handles = HashMap::default();
        self.insert_app_handle_for_window(&mut app_handles, wid);
        if app_handles.is_empty() {
            return;
        }
        crate::sys::trace::act("retake_focus_for_sent_window", &(space.get(), wid, activated));
        self.submit_raise(raise_manager::Event::RaiseRequest(RaiseRequest {
            raise_windows: Vec::new(),
            focus_window: Some((wid, None)),
            app_handles,
            focus_quiet: crate::actor::app::Quiet::No,
        }));
    }

    /// Rift has sent the window to another space itself (scripting
    /// addition). A frame write still pending for it was for the tree it is
    /// leaving; it must not be taken, when the window server reports the
    /// move, as a write still in flight to be believed over the report.
    pub(super) fn note_window_sent_to_space(&self, wsid: WindowServerId) {
        self.transaction_manager.clear_target_for_window(wsid);
    }

    /// Focuses `window` the way any focus change rift makes does: the layout
    /// records it, the raise carries the pointer along if it may move.
    fn focus_arrived_window(&mut self, changes: &mut Changes, window: WindowId) {
        self.reconcile_layout_response(
            changes,
            layout::EventResponse {
                focus_window: Some(window),
                ..Default::default()
            },
            None,
        );
    }

    /// Land on the display showing `space`, the way a space switch on the
    /// active display leaves you: focused on the window last used there,
    /// which pulls the pointer with it like any focus does. When the space
    /// has nothing rift knows of there is no window to focus, so focus its
    /// desktop and put the pointer in the middle of the display instead --
    /// but only when `mouse_follows_focus` is on and the pointer is not on
    /// that display already, the two things a focus-driven warp checks for
    /// itself.
    fn arrive_on_space(
        &mut self,
        changes: &mut Changes,
        space: SpaceId,
        frame: CGRect,
        preferred: Option<WindowId>,
    ) {
        if let Some(wid) = self.visible_focus_candidate_in_active_workspace(space, preferred) {
            debug!(?wid, space = space.get(), "Arriving on another display");
            self.focus_arrived_window(changes, wid);
            return;
        }
        debug!(space = space.get(), "Arriving on another display's empty space");
        self.focus_desktop_if_active_workspace_empty(space);
        if self.config.settings.mouse_follows_focus
            && !window_server::current_cursor_location().is_ok_and(|point| frame.contains(point))
        {
            changes.mouse_warp = Some(frame.mid());
        }
    }

    /// Finishes a `switch-to-space` whose display was already showing the
    /// space asked for (FO-03). macOS switched nothing, so focus and the
    /// pointer stayed on whatever display they were on -- and with one
    /// desktop on the laptop and the rest on the external, that made the
    /// command that names the laptop's desktop do nothing at all. yabai's
    /// `space --focus` puts you on the space it names, so arrive there.
    pub(super) fn arrive_on_already_shown_space(
        &mut self,
        changes: &mut Changes,
        space: SpaceId,
        preferred: Option<WindowId>,
    ) {
        if self.active_display_space() == Some(space)
            || self.is_mission_control_active()
            || self.is_in_drag()
        {
            return;
        }
        let Some(frame) = self.space_state.screen_by_space(space).map(|screen| screen.frame) else {
            return;
        };
        self.arrive_on_space(changes, space, frame, preferred);
    }

    /// The target frame, not the window server's: the server is still
    /// showing the window where the app opened it until the write lands. A
    /// pointer already inside it stays.
    pub(super) fn pay_post_arrange_focus_warp(&mut self, window: WindowId) {
        let Some(frame) = self.state.windows.window(window).map(|w| w.frame_monotonic) else {
            return;
        };
        if self.screen_for_point(frame.mid()).is_none()
            || window_server::current_cursor_location().is_ok_and(|cursor| frame.contains(cursor))
        {
            return;
        }
        self.warp_mouse(frame.mid());
    }
}
