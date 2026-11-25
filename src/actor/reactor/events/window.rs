use objc2_core_foundation::{CGRect, CGSize};
use tracing::{debug, trace};

use crate::actor::app::WindowId;
use crate::actor::reactor::events::EventOutcome;
use crate::actor::reactor::managers::DragManager;
use crate::actor::reactor::transaction_manager::TransactionManager;
use crate::actor::reactor::{DragState, Quiet, TransactionId, WindowState, utils};
use crate::layout_engine::LayoutEvent;
use crate::model::WindowVisibility;
use crate::sys::app::WindowInfo as Window;
use crate::sys::event::MouseState;
use crate::sys::geometry::SameAs;
use crate::sys::screen::SpaceId;
use crate::sys::window_server::WindowServerInfo;

/// How long after a display change a size report with no drag behind it is
/// taken for an echo rather than the user resizing a window.
const UNREAD_AFTER_DISPLAY_CHANGE: std::time::Duration = std::time::Duration::from_secs(10);

#[derive(Debug)]
pub struct WindowCreatedPayload {
    pub window_id: WindowId,
    pub window: Window,
    pub window_server_info: Option<WindowServerInfo>,
}

pub fn handle_window_created(
    state: &mut crate::model::RiftState,
    transactions: &TransactionManager,
    payload: WindowCreatedPayload,
) -> anyhow::Result<EventOutcome> {
    let WindowCreatedPayload {
        window_id: wid,
        window,
        window_server_info: ws_info,
    } = payload;
    if let Some(wsid) = window.sys_id {
        state.windows.track_window_server_id(wsid, wid);
        state.windows.clear_window_server_observed(wsid);
    }
    if let Some(info) = ws_info {
        state.windows.clear_window_server_observed(info.id);
        state.windows.track_window_server_info(info);
    }

    let window_state: WindowState = window.into();
    if let Some(wsid) = window_state.info.sys_id {
        transactions.store_txid(
            wsid,
            transactions.get_last_sent_txid(wsid),
            window_state.frame_monotonic,
        );
    }

    state.windows.insert_window(wid, window_state);
    let _ = utils::refresh_heuristic(state, wid);

    let outcome = EventOutcome::window_membership_changed(false, true);
    Ok(
        if state.windows.window(wid).is_some_and(WindowState::can_reconcile_admission) {
            outcome.with_created_window_finalization(wid)
        } else {
            outcome
        },
    )
}

#[derive(Debug, Clone, Copy)]
pub struct WindowDestroyedPayload {
    pub window: WindowId,
}

pub fn handle_window_destroyed(
    state: &mut crate::model::RiftState,
    transactions: &TransactionManager,
    drag: &mut DragManager,
    payload: WindowDestroyedPayload,
) -> anyhow::Result<EventOutcome> {
    let wid = payload.window;
    let window_server_id = match state.windows.record(wid) {
        Some(record) => record.window_server_id(),
        None => return Ok(EventOutcome::no_change()),
    };

    if let Some(ws_id) = window_server_id {
        transactions.remove_for_window(ws_id);
        state.windows.remove_window_server_state(ws_id);
    } else {
        debug!(?wid, "Received WindowDestroyed for unknown window - ignoring");
    }
    state.windows.remove_window(wid);

    if let DragState::PendingSwap { session, target } = &drag.drag_state {
        if session.window == wid || *target == wid {
            trace!(
                ?wid,
                "Clearing pending drag swap because a participant window was destroyed"
            );
            drag.drag_state = DragState::Inactive;
        }
    }

    let dragged_window = drag.dragged();
    let last_target = drag.last_target();
    if dragged_window == Some(wid) || last_target == Some(wid) {
        drag.reset();
        if dragged_window == Some(wid) {
            drag.drag_state = DragState::Inactive;
        }
    }

    if drag.skip_layout_for_window == Some(wid) {
        drag.skip_layout_for_window = None;
    }
    Ok(EventOutcome::window_membership_changed(true, false)
        .with_layout_event(LayoutEvent::WindowRemoved(wid)))
}

pub fn handle_window_minimized(
    state: &mut crate::model::RiftState,
    wid: WindowId,
    floating: bool,
) -> anyhow::Result<crate::actor::reactor::events::EventOutcome> {
    let server_id = if let Some(window) = state.windows.window_mut(wid) {
        if window.info.is_minimized {
            return Ok(crate::actor::reactor::events::EventOutcome::no_change());
        }
        window.info.is_minimized = true;
        window.info.sys_id
    } else {
        debug!(?wid, "Received WindowMinimized for unknown window - ignoring");
        return Ok(crate::actor::reactor::events::EventOutcome::no_change());
    };
    if let Some(ws_id) = server_id {
        state.windows.mark_window_hidden(ws_id);
    }
    state.windows.set_visibility(wid, WindowVisibility::Minimized);
    let _ = utils::refresh_heuristic(state, wid);
    // A minimized float is still a float. Plain `WindowRemoved` drops the
    // floating mark, and the `WindowAdded` that unminimizing sends does not
    // ask the app rules again, so the window came back tiled and stayed so.
    let removal = if floating {
        LayoutEvent::WindowRemovedPreserveFloating(wid)
    } else {
        LayoutEvent::WindowRemoved(wid)
    };
    Ok(
        crate::actor::reactor::events::EventOutcome::window_membership_changed(false, false)
            .with_layout_event(removal),
    )
}

#[derive(Debug, Clone, Copy)]
pub struct WindowDeminiaturizedPayload {
    pub window: WindowId,
    pub active_space: Option<SpaceId>,
}

pub fn handle_window_deminiaturized(
    state: &mut crate::model::RiftState,
    payload: WindowDeminiaturizedPayload,
) -> anyhow::Result<crate::actor::reactor::events::EventOutcome> {
    let WindowDeminiaturizedPayload { window: wid, active_space } = payload;
    match state.windows.window_mut(wid) {
        Some(window) => {
            if !window.info.is_minimized {
                return Ok(crate::actor::reactor::events::EventOutcome::no_change());
            }
            window.info.is_minimized = false;
        }
        None => {
            debug!(
                ?wid,
                "Received WindowDeminiaturized for unknown window - ignoring"
            );
            return Ok(crate::actor::reactor::events::EventOutcome::no_change());
        }
    }
    let _ = utils::refresh_heuristic(state, wid);
    state.windows.set_visibility(wid, WindowVisibility::Visible);

    let mut outcome = crate::actor::reactor::events::EventOutcome::no_change();
    if state.windows.window(wid).is_some_and(WindowState::is_admitted)
        && let Some(space) = active_space
    {
        outcome =
            crate::actor::reactor::events::EventOutcome::window_membership_changed(false, false)
                .with_layout_event(LayoutEvent::WindowAdded(space, wid));
    }
    Ok(outcome)
}

#[derive(Debug)]
pub struct WindowFrameChangedPayload {
    pub window: WindowId,
    pub new_frame: CGRect,
    pub mouse_state: Option<MouseState>,
    pub old_space: Option<SpaceId>,
    pub new_space: Option<SpaceId>,
    pub old_space_active: bool,
    pub new_space_active: bool,
    pub active_resize_space: Option<SpaceId>,
    pub pending_target_space: Option<SpaceId>,
    pub assigned_space: Option<SpaceId>,
    pub keep_assigned_for_scrolling: bool,
    /// Whether the user's pointer can be what moved the window. A window
    /// that moved while the button was down for some other window is not
    /// being dragged, and must not take the drag over.
    pub pointer_may_hold: bool,
    pub screens: Vec<(SpaceId, CGRect, Option<String>)>,
}

pub enum FrameChangeDisposition {
    Handled,
    /// The window acknowledged a frame write but came back bigger than asked:
    /// it has a minimum size it did not tell anyone about.
    HandledRefusedSize {
        requested: CGSize,
        observed: CGSize,
    },
    NeedsGeometryAnalysis,
}

pub fn classify_window_frame_change(
    state: &mut crate::model::RiftState,
    transactions: &TransactionManager,
    drag: &mut DragManager,
    wid: WindowId,
    new_frame: CGRect,
    last_seen: Option<TransactionId>,
    requested: bool,
    mouse_state: &mut Option<MouseState>,
    pointer_may_hold: bool,
    mission_control_active: bool,
) -> FrameChangeDisposition {
    let Some(window) = state.windows.window(wid) else {
        query_mouse_for_active_drag(drag, mouse_state);
        return FrameChangeDisposition::Handled;
    };
    let server_id = window.info.sys_id;

    if mission_control_active {
        drag.reset();
        drag.drag_state = DragState::Inactive;
        drag.skip_layout_for_window = None;
        return FrameChangeDisposition::Handled;
    }

    // A report with the button down is the user moving the window. It is
    // never an echo of rift's own write — a held window is not laid out —
    // so it is never stale, whatever transaction it trails. Discarding it
    // lost whole drags: no session, no drop resolution, and a stale frame
    // stored at release.
    // Only a window the pointer can be holding, though: one that moves with
    // the button down for another is answering one of rift's arranges.
    let user_is_dragging = *mouse_state == Some(MouseState::Down) && pointer_may_hold;
    // The user has the window, so whatever write was still pending for it
    // aimed at a slot it is no longer in. Left on the books, it matched the
    // drop's own target — the same slot — and the arrange skipped the write
    // as already requested: the window stayed where it was dropped until a
    // later sweep happened to clear the entry.
    if user_is_dragging && let Some(server) = server_id {
        transactions.clear_target_for_window(server);
    }
    if let Some(server) = server_id
        && !user_is_dragging
        && let Some(target) = transactions.get_target_frame(server)
        && let Some(seen) = last_seen
    {
        if seen != transactions.get_last_sent_txid(server) {
            // A reply to a write rift has since superseded. Usually right to
            // ignore -- but a size refusal dropped here is never seen again,
            // because the app does not report a size that does not change, so
            // record the ones that would have been refusals.
            if new_frame.size.width > target.size.width + 1.0
                || new_frame.size.height > target.size.height + 1.0
            {
                crate::sys::trace::act(
                    "refusal_stale",
                    &serde_json::json!({
                        "wid": wid.idx.get(),
                        "seen": seen,
                        "last_sent": transactions.get_last_sent_txid(server),
                        "asked": [target.size.width, target.size.height],
                        "got": [new_frame.size.width, new_frame.size.height],
                    }),
                );
            }
            query_mouse_for_active_drag(drag, mouse_state);
            return FrameChangeDisposition::Handled;
        }
        if mouse_state.is_none() {
            *mouse_state = crate::sys::event::get_mouse_state();
        }
        if *mouse_state == Some(MouseState::Down) && pointer_may_hold {
            transactions.clear_target_for_window(server);
        } else {
            if new_frame.same_as(target) {
                transactions.clear_target_for_window(server);
            }
            if let Some(window) = state.windows.window_mut(wid) {
                window.frame_monotonic = new_frame;
            }
            let refused = new_frame.size.width > target.size.width + 1.0
                || new_frame.size.height > target.size.height + 1.0;
            return if refused {
                FrameChangeDisposition::HandledRefusedSize {
                    requested: target.size,
                    observed: new_frame.size,
                }
            } else {
                FrameChangeDisposition::Handled
            };
        }
    }
    if requested {
        query_mouse_for_active_drag(drag, mouse_state);
        if let Some(window) = state.windows.window_mut(wid) {
            // The reply to a write, with no write on the books to compare it
            // against: accepted whatever size it is. If it is larger than what
            // rift last had, it may be a refusal nobody checked -- record it.
            let before = window.frame_monotonic.size;
            if new_frame.size.width > before.width + 1.0
                || new_frame.size.height > before.height + 1.0
            {
                crate::sys::trace::act(
                    "refusal_untracked",
                    &serde_json::json!({
                        "wid": wid.idx.get(),
                        "had": [before.width, before.height],
                        "got": [new_frame.size.width, new_frame.size.height],
                        "seen": last_seen,
                    }),
                );
            }
            window.frame_monotonic = new_frame;
        }
        if let Some(server) = server_id {
            transactions.clear_target_for_window(server);
        }
        return FrameChangeDisposition::Handled;
    }

    if mouse_state.is_none() {
        *mouse_state = crate::sys::event::get_mouse_state();
    }
    FrameChangeDisposition::NeedsGeometryAnalysis
}

fn query_mouse_for_active_drag(drag: &DragManager, mouse_state: &mut Option<MouseState>) {
    if mouse_state.is_none()
        && matches!(
            drag.drag_state,
            DragState::Active { .. } | DragState::PendingSwap { .. }
        )
    {
        *mouse_state = crate::sys::event::get_mouse_state();
    }
}

pub fn handle_window_frame_changed(
    state: &mut crate::model::RiftState,
    layout: &mut crate::actor::reactor::managers::LayoutManager,
    drag: &mut DragManager,
    payload: WindowFrameChangedPayload,
) -> anyhow::Result<EventOutcome> {
    let WindowFrameChangedPayload {
        window: wid,
        new_frame,
        mouse_state,
        old_space,
        new_space,
        old_space_active,
        new_space_active,
        active_resize_space,
        pending_target_space,
        assigned_space,
        keep_assigned_for_scrolling,
        pointer_may_hold,
        screens,
    } = payload;
    let mut outcome = EventOutcome::default();
    let Some(window) = state.windows.window(wid) else {
        return Ok(outcome);
    };
    let server_id = window.info.sys_id;
    let old_frame = window.frame_monotonic;

    if !old_space_active && !new_space_active {
        return Ok(outcome);
    }
    if old_frame.same_as(new_frame) {
        return Ok(outcome);
    }
    if let Some(window) = state.windows.window_mut(wid) {
        window.frame_monotonic = new_frame;
    }
    outcome = EventOutcome::layout_changed(false);

    // External moves as well as resizes are authoritative for floating layouts.
    // Requested frame acknowledgements have already been filtered by the classifier.
    if let Some(space) = assigned_space.or(old_space)
        && Some(space) == new_space
        && let Some(workspace) = layout
            .layout_engine
            .virtual_workspace_manager()
            .workspace_for_window(&state.windows, space, wid)
        && layout.layout_engine.virtual_workspace_manager().workspaces[workspace].layout_mode()
            == crate::common::config::LayoutMode::Floating
    {
        layout.layout_engine.store_floating_position(space, workspace, wid, new_frame);
    }

    let dragging = (mouse_state == Some(MouseState::Down)
        || matches!(
            drag.drag_state,
            DragState::Active { .. } | DragState::PendingSwap { .. }
        ))
        && pointer_may_hold;
    if dragging {
        let needs_session = !matches!(
            &drag.drag_state,
            DragState::Active { session } | DragState::PendingSwap { session, .. }
                if session.window == wid
        );
        if needs_session {
            drag.drag_state = DragState::Active {
                session: crate::actor::reactor::DragSession {
                    window: wid,
                    last_frame: old_frame,
                    origin_space: old_space,
                    settled_space: old_space,
                    layout_dirty: false,
                },
            };
        }
        // A pending swap is still a live drag: `last_frame` and `settled_space` are
        // what mouse-up uses to place the window and choose its final space, so
        // freezing them here strands the window at the position where the swap
        // candidate was first scored instead of where the user released it.
        if let DragState::Active { session } | DragState::PendingSwap { session, .. } =
            &mut drag.drag_state
        {
            session.last_frame = new_frame;
            session.layout_dirty = true;
            if session.settled_space != new_space {
                session.settled_space = new_space;
            }
        }
        drag.skip_layout_for_window = Some(wid);
        if !old_frame.size.same_as(new_frame.size) {
            if active_resize_space.is_some() {
                outcome = outcome.with_layout_event(LayoutEvent::WindowResized {
                    wid,
                    old_frame,
                    new_frame,
                    screens,
                });
            }
        } else {
            outcome.drag_swap_evaluations.push((wid, new_frame));
        }
    } else {
        drag.skip_layout_for_window = Some(wid);
        // A float moved or resized by something other than a drag — the app
        // itself, a keyboard move, an app whose accessibility never reports
        // the drag (Lightroom) — is now where it is. Its stored frame must
        // follow, or the next arrange puts it back where it used to be.
        if old_space == new_space
            && let Some(space) = new_space
            && layout.layout_engine.is_window_floating(wid)
            && let Some(workspace) = layout
                .layout_engine
                .virtual_workspace_manager()
                .workspace_for_window(&state.windows, space, wid)
        {
            // Some apps' accessibility reports lag or are plain wrong about
            // the main window (Lightroom); the window server is the truth.
            let frame = server_id
                .and_then(crate::sys::window_server::live_window_frame)
                .unwrap_or(new_frame);
            if let Some(window) = state.windows.window_mut(wid) {
                window.frame_monotonic = frame;
            }
            layout.layout_engine.follow_floating_position(space, workspace, wid, frame);
        }
        if old_space != new_space {
            if pending_target_space.is_some()
                && assigned_space == pending_target_space
                && new_space != pending_target_space
            {
                return Ok(outcome);
            }
            if keep_assigned_for_scrolling {
                return Ok(outcome);
            }
            outcome = outcome.with_layout_event(LayoutEvent::WindowRemovedPreserveFloating(wid));
            if let Some(space) = new_space {
                if let Some(server) = server_id {
                    state.windows.set_window_server_space(server, Some(space));
                    state.windows.mark_window_visible(server);
                }
                if new_space_active
                    && state.windows.window(wid).is_some_and(WindowState::is_admitted)
                {
                    if let Some(workspace) = layout.layout_engine.active_workspace(space) {
                        let _ = layout
                            .layout_engine
                            .virtual_workspace_manager_mut()
                            .assign_window_to_workspace(&mut state.windows, space, wid, workspace);
                    }
                    outcome = outcome.with_layout_event(LayoutEvent::WindowAdded(space, wid));
                }
            } else if let Some(server) = server_id {
                state.windows.set_window_server_space(server, None);
            }
        } else if !old_frame.size.same_as(new_frame.size) && old_space_active {
            // Apps implementing non-native fullscreen (Firefox with
            // full-screen-api.macos-native-full-screen=false, etc.) resize
            // their own window to cover the screen with no mouse involved.
            // Folding that transient frame into the layout rewrites the
            // split ratios and wrecks the workspace arrangement. Like
            // AeroSpace, never incorporate a programmatic full-screen-sized
            // resize: leave the tree untouched while it covers the screen,
            // and re-assert the stored layout once it shrinks back.
            let covers = |frame: &objc2_core_foundation::CGRect| {
                screens.iter().any(|(_, screen_frame, _)| {
                    frame.origin.x <= screen_frame.origin.x + 1.0
                        && frame.origin.y <= screen_frame.origin.y + 1.0
                        && frame.size.width >= screen_frame.size.width - 2.0
                        && frame.size.height >= screen_frame.size.height - 2.0
                })
            };
            // Only a *transition* into or out of covering the screen is a
            // self-fullscreen event. Testing the new frame alone would swallow
            // every resize of a window that already filled its screen — a
            // window sized to the full screen is perfectly ordinary — and the
            // layout would stop tracking it.
            let entering = covers(&new_frame) && !covers(&old_frame);
            let leaving = covers(&old_frame) && !covers(&new_frame);
            // Nor one the window server moved as a whole. A hand resizing a
            // window moves one edge per axis, or both about a fixed centre; a
            // relocation moves both and the centre with them, or puts the
            // window off the screens it is laid out on. As a display arrives,
            // macOS moves windows to where they last were on it -- cascaded,
            // resized, partly off the display they are still on -- a beat
            // before the display change reaches rift, and read as tile edges
            // those frames moved the splits past the edge of the screen: the
            // next arrange handed a TextEdit a 115px slot.
            let moved_whole = |a0: f64, a1: f64, b0: f64, b1: f64| {
                (b0 - a0).abs() > 0.5
                    && (b1 - a1).abs() > 0.5
                    && ((b0 + b1) / 2.0 - (a0 + a1) / 2.0).abs() > 8.0
            };
            let off_screen = !screens.iter().any(|(_, screen_frame, _)| {
                let mid = new_frame.mid();
                mid.x >= screen_frame.origin.x
                    && mid.x <= screen_frame.max().x
                    && mid.y >= screen_frame.origin.y
                    && mid.y <= screen_frame.max().y
            });
            let relocated = moved_whole(
                old_frame.origin.x,
                old_frame.max().x,
                new_frame.origin.x,
                new_frame.max().x,
            ) || moved_whole(
                old_frame.origin.y,
                old_frame.max().y,
                new_frame.origin.y,
                new_frame.max().y,
            ) || (!screens.is_empty() && off_screen);
            if entering {
                // Keep layout state pristine while it covers the screen.
            } else if leaving {
                // Leaving self-fullscreen: snap the window back into its
                // slot instead of deriving new ratios from the restored frame.
                outcome = outcome.with_arrange_passes(1);
            } else if crate::sys::display_churn::since_display_change()
                .is_some_and(|since| since < UNREAD_AFTER_DISPLAY_CHANGE)
            {
                // Not the user's either. In the seconds after a display
                // change a report of a new size, with no drag behind it, is
                // an echo -- an app answering a write rift has since taken
                // back, or catching up with one macOS undid. Read as a
                // resize, a late answer to a full-width write, made while a
                // window was briefly alone on its desktop, arrived after its
                // neighbour was back and marked it fullscreen-within-gaps:
                // it covered the neighbour for good (`commute`). The arrange
                // puts it back in its tile instead.
                crate::sys::trace::act(
                    "resize_ignored_after_display_change",
                    &(wid.idx.get(), new_frame.size.width, new_frame.size.height),
                );
                outcome = outcome.with_arrange_passes(1);
            } else if relocated {
                crate::sys::trace::act(
                    "resize_ignored_relocation",
                    &(wid.idx.get(), new_frame.origin.x, new_frame.origin.y),
                );
                // Not put back here, though it sits over its neighbours until
                // the display change settles. macOS moves these windows as a
                // display arrives or the arrangement changes, in the same
                // millisecond as the reconfiguration, and a write then uses
                // geometry that is about to be wrong: putting the tile back as
                // the external became main wrote a window to coordinates that
                // were the other display's a moment later, and macOS moved it
                // there. The arrange that follows the change puts it back.
            } else {
                outcome.arrange.is_resize = true;
                outcome = outcome.with_layout_event(LayoutEvent::WindowResized {
                    wid,
                    old_frame,
                    new_frame,
                    screens,
                });
            }
        }
    }

    if handle_mouse_up_if_needed(drag, false, mouse_state) {
        outcome.dispatch_mouse_up = true;
    }
    Ok(outcome)
}

#[derive(Debug)]
pub struct WindowTitleChangedPayload {
    pub window: WindowId,
    pub title: String,
}

pub fn handle_window_title_changed(
    state: &mut crate::model::RiftState,
    payload: WindowTitleChangedPayload,
) -> anyhow::Result<crate::actor::reactor::events::EventOutcome> {
    let WindowTitleChangedPayload { window: wid, title: new_title } = payload;
    if let Some(window) = state.windows.window_mut(wid) {
        let previous_title = window.info.title.clone();
        if previous_title == new_title {
            return Ok(crate::actor::reactor::events::EventOutcome::no_change());
        }
        window.info.title = new_title.clone();
        let mut outcome = crate::actor::reactor::events::EventOutcome::no_change()
            .with_window_title_broadcast(wid, previous_title, new_title);
        outcome.reapply_app_rules.push(wid);
        return Ok(outcome);
    }
    Ok(crate::actor::reactor::events::EventOutcome::no_change())
}

#[derive(Debug, Clone, Copy)]
pub struct MouseMovedPayload {
    pub window: Option<WindowId>,
    pub should_sync: bool,
    pub is_main: bool,
    pub needs_layout_sync: bool,
    pub active_space: Option<SpaceId>,
}

pub fn handle_mouse_moved_over_window(
    apps: &crate::actor::reactor::managers::AppManager,
    payload: MouseMovedPayload,
) -> anyhow::Result<crate::actor::reactor::events::EventOutcome> {
    let Some(window) = payload.window else {
        return Ok(crate::actor::reactor::events::EventOutcome::default());
    };
    if !payload.should_sync || (payload.is_main && !payload.needs_layout_sync) {
        return Ok(crate::actor::reactor::events::EventOutcome::default());
    }

    let mut outcome = crate::actor::reactor::events::EventOutcome::default();
    if !payload.is_main {
        let mut app_handles = crate::common::collections::HashMap::default();
        if let Some(app) = apps.apps.get(&window.pid) {
            app_handles.insert(window.pid, app.handle.clone());
        }
        outcome = outcome.with_raise_request(crate::actor::raise_manager::Event::RaiseRequest(
            crate::actor::raise_manager::RaiseRequest {
                raise_windows: vec![vec![window]],
                focus_window: Some((window, None)),
                app_handles,
                focus_quiet: Quiet::Yes,
            },
        ));
    }
    if let Some(space) = payload.active_space {
        outcome = outcome.with_layout_event(LayoutEvent::WindowFocused(space, window));
    }
    Ok(outcome)
}
fn handle_mouse_up_if_needed(
    drag: &mut DragManager,
    mission_control_active: bool,
    mouse_state: Option<MouseState>,
) -> bool {
    if mission_control_active {
        drag.reset();
        drag.drag_state = DragState::Inactive;
        drag.skip_layout_for_window = None;
        return false;
    }

    if mouse_state == Some(MouseState::Up)
        && matches!(
            drag.drag_state,
            DragState::Active { .. } | DragState::PendingSwap { .. }
        )
    {
        return true;
    }
    false
}
