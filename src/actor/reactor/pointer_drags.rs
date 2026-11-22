//! The fork's pointer drags on the merged drag model: modifier moves and
//! resizes from `[settings.mouse]`, the tile-edge grab and the float-strip
//! takeover, whose presses the input tap claims (DR-13, DR-15 to DR-25).
//!
//! Upstream's drag model carries them, a session in `DragActor` fed with
//! positions from the tap's publisher. What upstream has no counterpart for
//! lives here: the window a press belongs to, which edges a resize moves, the
//! base it is measured from, how a step reaches the layout, and the frames the
//! tap hit-tests presses against.

use std::time::Duration;

use objc2_core_foundation::{CGPoint, CGRect, CGSize};
use tracing::{debug, info};

use super::{Changes, LayoutEvent, Presentation, Reactor};
use crate::actor::app::WindowId;
use crate::actor::drag::{DragKind, DragSource, MouseButton, ResizeEdges};
use crate::actor::input::FLOAT_STRIP_HEIGHT;
use crate::sys::geometry::CGRectExt;
use crate::sys::window_server::WindowServerId;

/// How long after a rift-driven drag a press on the same window measures from
/// where rift drove it rather than from the app's report, which trails the
/// writes by a frame or two (DR-21). Generous next to the few milliseconds
/// the reports lag by, and far short of the time it takes to reach for an
/// edge again.
pub(super) const SETTLE: Duration = Duration::from_millis(250);

/// The fork's drag state the merged `DragManager` carries.
#[derive(Default)]
pub(super) struct PointerDrags {
    /// The window a rift-driven drag last ended on, the frame rift had sent it
    /// to, and when.
    left_at: Option<(WindowId, CGRect, std::time::Instant)>,
    /// The tables last pushed to the input tap, to push only changes.
    tile_frames: Vec<(u32, i32, CGRect)>,
    float_strips: Vec<(u32, i32, CGRect)>,
    /// A float dropped straddling the display seam, under watch (DR-12).
    pub(super) seam_finish: Option<super::drops::SeamFinish>,
    /// The dragged float whose own notifications are stopped (DR-11).
    pub(super) silenced: Option<WindowId>,
    /// When a dragged float's desktop was last matched to its display.
    pub(super) space_synced_at: Option<std::time::Instant>,
    /// An inventory of every app is owed for after the drag (DR-14).
    pub(super) inventories_owed: bool,
    /// Where the glass overlay was last aimed, `(screen, region)`, while it
    /// is up (UI-01, UI-02).
    pub(super) overlay: Option<(CGRect, CGRect)>,
    /// A float toggle's halo asked for while a drag held the arrange back,
    /// flashed once the window has been placed.
    pub(super) halo: Option<(WindowId, bool)>,
    /// The desktop a window dropped on a target is pinned to until the
    /// window server agrees (DR-07).
    pub(super) drop_pin: Option<super::drops::DropPin>,
}

impl PointerDrags {
    /// Forgets where the overlay was aimed, so the next sync aims it again.
    pub(super) fn reset_overlay(&mut self) { self.overlay = None; }
}

impl Reactor {
    /// The window a modifier press belongs to: the one the tap named, or the
    /// one under the cursor for upstream's own bindings, which name none.
    pub(super) fn window_for_modifier_press(
        &self,
        window: Option<WindowServerId>,
        point: CGPoint,
    ) -> Option<WindowId> {
        let Some(window_server_id) = window else {
            return self.window_id_under_cursor();
        };
        let wid = self.window_for_press(window_server_id, point);
        if wid.is_none() {
            info!(
                ?window_server_id,
                ?point,
                "Modifier drag: pressed on a window rift does not track, and no tracked \
                 window contains the point; the gesture is swallowed"
            );
        }
        wid
    }

    /// The window a press belongs to.
    ///
    /// Usually the window server id under the pointer is one rift tracks and
    /// this is a lookup. It is not always: an app drawing with several
    /// surfaces -- Electron ones routinely do, and ChatGPT and Zen are both
    /// Electron -- can have a child surface under the pointer that rift never
    /// tracked. Failing there meant the press did nothing at all, only on some
    /// windows and not others: "sometimes the modifier drag does not register"
    /// (DR-25). So fall back to the tracked window the press landed in, the
    /// smallest first: windows overlap, and the smallest one containing a
    /// point is the one in front far more often than not.
    pub(super) fn window_for_press(
        &self,
        window_server_id: WindowServerId,
        at: CGPoint,
    ) -> Option<WindowId> {
        if let Some(wid) = self.state.windows.tracked_window_id(window_server_id) {
            return Some(wid);
        }
        let best = self
            .state
            .windows
            .iter_windows()
            .filter(|(wid, window)| {
                self.state.windows.is_admitted(*wid) && window.frame_monotonic.contains(at)
            })
            .map(|(wid, window)| (wid, window.frame_monotonic.size))
            .min_by(|(_, a), (_, b)| (a.width * a.height).total_cmp(&(b.width * b.height)))
            .map(|(wid, _)| wid);
        if let Some(wid) = best {
            info!(
                ?window_server_id,
                ?wid,
                "Modifier drag: press landed on an untracked surface; attributed to the \
                 tracked window it is inside"
            );
        }
        best
    }

    /// Starts a modifier resize for a press the tap claimed (DR-16, DR-19).
    ///
    /// Which edges move is decided here, from where in the window the press
    /// landed, exactly as dragging a corner would: press in the left half and
    /// the left edge follows the cursor. Deciding it per movement instead is
    /// what made the window travel the wrong way.
    pub(super) fn begin_modifier_resize(
        &mut self,
        button: MouseButton,
        point: CGPoint,
        window: Option<WindowServerId>,
    ) {
        let Some(wid) = self.window_for_modifier_press(window, point) else {
            return;
        };
        let Some(frame) = self.state.windows.window(wid).map(|w| w.frame_monotonic) else {
            return;
        };
        let origin = self.origin_frame_for_drag(wid, frame);
        let edges = self.movable_edges(wid, origin, ResizeEdges::from_press(origin, point));
        self.begin_rift_resize(wid, button, point, origin, edges);
    }

    /// Starts a resize for a press on the boundary between two tiles, moving
    /// the edges the tap found the pointer on (DR-23). From here it is the
    /// same gesture as a modifier resize.
    pub(super) fn begin_edge_resize(
        &mut self,
        window: WindowServerId,
        point: CGPoint,
        edges: ResizeEdges,
    ) {
        let Some(wid) = self.state.windows.tracked_window_id(window) else {
            return;
        };
        let Some(frame) = self.state.windows.window(wid).map(|w| w.frame_monotonic) else {
            return;
        };
        let origin = self.origin_frame_for_drag(wid, frame);
        self.begin_rift_resize(wid, MouseButton::Left, point, origin, edges);
    }

    fn begin_rift_resize(
        &mut self,
        wid: WindowId,
        button: MouseButton,
        point: CGPoint,
        origin: CGRect,
        edges: ResizeEdges,
    ) {
        if !self.can_start_drag(wid) {
            info!(
                ?wid,
                "Modifier drag: rift cannot take hold of that window now; no drag started"
            );
            return;
        }
        let server_id = self.state.windows.window(wid).and_then(|w| w.info.sys_id);
        let space = self
            .assigned_space_for_window_id(wid)
            .or_else(|| self.best_space_for_window(&origin, server_id));
        self.take_drag_authority(wid, origin);
        // Reaching for an edge is a request for a size, and a minimum rift
        // merely inferred should not stand in its way: if the app truly
        // refuses, the refusal is learnt again after the drag (162c778).
        self.forget_inferred_minimums_for_resize(wid);
        let tiled = !self.layout_manager.layout_engine.is_window_floating(wid);
        debug!(?wid, ?edges, tiled, "rift-driven resize beginning");
        self.drag_manager.actor.begin_resize(
            DragSource {
                window: wid,
                origin_frame: origin,
                last_frame: origin,
                origin_space: space,
                current_space: space,
                tiled,
            },
            button,
            point,
            edges,
        );
    }

    /// Hands a rift-driven resize's newest step on: a float's frame is
    /// written directly, a tile's change goes to the layout as the resize it
    /// is, which moves the boundary its edge owns and carries the neighbour
    /// with it (DR-17). The arrange is not deferred for the drag and is not
    /// animated: each update would start an animation the next replaces, and
    /// the window would never reach its frame (DR-22). Returns whether this
    /// was a resize at all.
    pub(super) fn continue_rift_resize(&mut self, changes: &mut Changes) -> bool {
        let Some(edges) = self.drag_manager.actor.kind().and_then(DragKind::resize_edges) else {
            return false;
        };
        let Some((wid, from, to)) = self.drag_manager.actor.resize_update() else {
            return true;
        };
        let floating = self.layout_manager.layout_engine.is_window_floating(wid);
        let source = self.drag_manager.actor.source();
        let pointer = self.drag_manager.actor.pointer();
        let space = self
            .assigned_space_for_window_id(wid)
            .or_else(|| source.and_then(|source| source.origin_space));
        // The pointer, beside the size it produced. Everything else here is
        // rift talking to itself -- what it decided, from what base, with
        // which edge -- and all of it can be self-consistent while the window
        // still moves against the hand. Only the cursor says which way the
        // user went (DR-19).
        crate::sys::trace::act(
            "modifier_drag",
            &serde_json::json!({
                "wid": wid.idx.get(),
                "cursor_x": pointer.map(|(at, _)| at.x),
                "dx": pointer.map(|(at, anchor)| at.x - anchor.x),
                "action": "Resize",
                "floating": floating,
                "edges": [edges.horizontal, edges.vertical],
                "origin": source.map(|s| [s.origin_frame.origin.x, s.origin_frame.size.width]),
                "old": [from.origin.x, from.size.width],
                "new": [to.origin.x, to.size.width],
                "space": space,
            }),
        );
        if floating {
            self.write_resized_float(wid, to);
            return true;
        }
        let screens: Vec<_> = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| Some((screen.space?, screen.frame, screen.display_uuid_owned())))
            .collect();
        self.reconcile_layout_event(changes, LayoutEvent::WindowResized {
            wid,
            old_frame: from,
            new_frame: to,
            screens: screens.into(),
        });
        if let Some(space) = space {
            let change = changes.arrange(Some(space), Presentation::Resize);
            change.layout_changed = true;
            change.during_drag = true;
        }
        true
    }

    /// A float's resize step, written as a drag's interactive frame -- the
    /// newest one per window replaces any the app has not taken yet -- with
    /// its size, which a move's frames leave alone.
    fn write_resized_float(&mut self, wid: WindowId, frame: CGRect) {
        if self.refreshes_blocked() || !self.state.windows.can_place_window(wid) {
            return;
        }
        let Some(app) = self.app_manager.apps.get(&wid.pid) else {
            return;
        };
        if !app.handle.can_write_frames() {
            return;
        }
        let transaction = match self.state.windows.window(wid).and_then(|w| w.info.sys_id) {
            Some(wsid) => self.transaction_manager.begin(wsid, frame),
            None => Default::default(),
        };
        app.handle.send_interactive_frame(
            wid,
            frame,
            true,
            transaction,
            crate::actor::app::FrameSource::Drag,
        );
    }

    /// The edges a press chose, turned round where the chosen one cannot move
    /// (DR-19, `c70ddfe`).
    ///
    /// A tiled window's edge against the screen has nothing to trade width
    /// with, so the layout takes a change to it out of the opposite edge --
    /// in the opposite direction. Pressing in the right half of the rightmost
    /// window and dragging left moved its left edge right by as much as the
    /// pointer went left: "it resizes the opposite way from my drag". Where
    /// the other side has a neighbour, that edge is the one the gesture moves,
    /// so it follows the pointer. A window with neighbours on neither side, or
    /// on both, keeps what the press chose; a floating one moves any edge.
    pub(super) fn movable_edges(
        &mut self,
        wid: WindowId,
        frame: CGRect,
        edges: ResizeEdges,
    ) -> ResizeEdges {
        let Some(space) = self.best_space_for_window_id(wid) else {
            return edges;
        };
        if !self.layout_manager.layout_engine.is_window_tiled(wid) {
            return edges;
        }
        let others: Vec<CGRect> = self
            .laid_out_tiles(space)
            .into_iter()
            .filter(|(w, _)| *w != wid)
            .map(|(_, f)| f)
            .collect();
        // Beside the window on that side, overlapping it along the edge. Gaps
        // separate neighbours, so "beside" is anything past the edge at all.
        let overlaps_y = |f: &CGRect| f.min().y < frame.max().y && f.max().y > frame.min().y;
        let overlaps_x = |f: &CGRect| f.min().x < frame.max().x && f.max().x > frame.min().x;
        let left = others.iter().any(|f| overlaps_y(f) && f.max().x <= frame.min().x + 1.0);
        let right = others.iter().any(|f| overlaps_y(f) && f.min().x >= frame.max().x - 1.0);
        let above = others.iter().any(|f| overlaps_x(f) && f.max().y <= frame.min().y + 1.0);
        let below = others.iter().any(|f| overlaps_x(f) && f.min().y >= frame.max().y - 1.0);
        let turn = |chosen: Option<bool>, before: bool, after: bool| match chosen {
            Some(true) if !before && after => Some(false),
            Some(false) if !after && before => Some(true),
            other => other,
        };
        ResizeEdges {
            horizontal: turn(edges.horizontal, left, right),
            vertical: turn(edges.vertical, above, below),
        }
    }

    /// Lets go of every inferred minimum on the desktop a resize starts on,
    /// not just the grabbed window's. A tiled resize moves the boundary
    /// between windows, so the grabbed window can only grow if its neighbour
    /// shrinks, and a minimum wrongly inferred for the neighbour limits the
    /// travel just as surely: ChatGPT would not resize until Zen was resized
    /// first. The app's own minimum, from AX, stays for every window.
    pub(super) fn forget_inferred_minimums_for_resize(&mut self, wid: WindowId) {
        let windows = match self.best_space_for_window_id(wid) {
            Some(space) => {
                self.layout_manager.layout_engine.windows_on_space_in_layout_order(space)
            }
            None => Vec::new(),
        };
        for other in windows.into_iter().chain(std::iter::once(wid)) {
            let ax_min = self.state.windows.window(other).and_then(|w| w.info.min_size);
            self.layout_manager.layout_engine.forget_observed_min_size(other, ax_min);
        }
    }

    /// Where a drag starting now should measure from (DR-21, `476942a`,
    /// `425e8e4`).
    ///
    /// For a tiled window, the layout's own answer rather than the app's: the
    /// report is a frame or two behind while a drag is in flight, so at a
    /// spasm's rate the base was stale and usually smaller than the window
    /// really was, and the window shrank while the pointer grew it. A
    /// floating window's frame is its own, so its report is the truth --
    /// except while the last drag's writes are still arriving, when where
    /// rift drove it is truer than what the app has got round to reporting:
    /// sixteen cycles that should have cancelled out walked a window from
    /// 617px to 260px when each press measured from the report.
    pub(super) fn origin_frame_for_drag(&mut self, wid: WindowId, reported: CGRect) -> CGRect {
        if self.layout_manager.layout_engine.is_window_tiled(wid)
            && let Some(space) = self.best_space_for_window_id(wid)
            && let Some((_, frame)) =
                self.laid_out_tiles(space).into_iter().find(|(w, _)| *w == wid)
        {
            return frame;
        }
        match self.drag_manager.pointer_drags.left_at {
            Some((window, frame, at))
                if window == wid
                    && crate::sys::trace::now().saturating_duration_since(at) < SETTLE =>
            {
                frame
            }
            // Past the settle, where the window server has the window. The
            // app's reports are silenced while rift drags it and the drag's
            // writes are never read back, so the model can still hold the
            // frame from before the last drag: a float flung down to its
            // minimum and grabbed again in its right half was measured
            // against its old width, and grew from the left (pointer-resize's
            // `fling-back`).
            _ => self
                .state
                .windows
                .window(wid)
                .and_then(|window| window.info.sys_id)
                .and_then(crate::sys::window_server::live_window_frame)
                .unwrap_or(reported),
        }
    }

    /// Remembers where a rift-driven drag left its window: the frame rift
    /// last sent, which is not where the drag aimed whenever a limit came
    /// between the two, or the window's own frame once nothing is pending
    /// (`573ea60`). Returns it.
    pub(super) fn note_rift_drag_left(&mut self, source: &DragSource) -> Option<CGRect> {
        let wsid = self.state.windows.window(source.window).and_then(|w| w.info.sys_id);
        let pending = wsid
            .and_then(|wsid| self.transaction_manager.store.get(&wsid))
            .and_then(|record| record.target());
        // With nothing pending the app has caught up, and where it left the
        // window is the truth -- but not the model's frame, which still holds
        // the one the drag began at: the app's reports are silenced while rift
        // drags its window, and the drag's own writes are never read back
        // (`write_interactive_frame`). An app that refused part of the gesture,
        // held at its minimum size, left the window somewhere else, and the
        // next press, measured from the old frame, took the wrong edge: a
        // float flung down to its minimum and grabbed again in its right half
        // grew from the left and slid the whole window over (pointer-resize's
        // `fling-back`). So the window server is asked, and its answer is the
        // window's frame from here on.
        if pending.is_none()
            && let Some(live) = wsid.and_then(crate::sys::window_server::live_window_frame)
            && let Some(window) = self.state.windows.window_mut(source.window)
        {
            window.frame_monotonic = live;
        }
        let window = self.state.windows.window(source.window);
        let left_at = pending.or_else(|| window.map(|w| w.frame_monotonic));
        self.drag_manager.pointer_drags.left_at = Some((
            source.window,
            left_at.unwrap_or(source.last_frame),
            crate::sys::trace::now(),
        ));
        window.map(|w| w.frame_monotonic)
    }

    /// The frames `space`'s tiles are laid out at, as the arrange would give
    /// them.
    fn laid_out_tiles(&mut self, space: crate::sys::screen::SpaceId) -> Vec<(WindowId, CGRect)> {
        let Some((frame, gaps)) = self.space_state.screen_by_space(space).map(|screen| {
            let gaps = self
                .config
                .settings
                .layout
                .gaps
                .effective_for_display(screen.display_uuid_opt());
            (screen.frame, gaps)
        }) else {
            return Vec::new();
        };
        let reserve = self.config.settings.ui.stack_line.reserve();
        self.layout_manager.layout_engine.calculate_layout(space, frame, &gaps, reserve)
    }

    /// Keeps the input tap's picture of the tiles and the floats' grab strips
    /// current, so a press can be hit-tested inside the callback without
    /// asking the reactor (DR-13, DR-23). Only participating tiles of shown
    /// desktops count: a set-aside leaf is nothing to grab. Pushed only when
    /// they change.
    pub(super) fn sync_input_drag_tables(&mut self) {
        let mouse = self.config.settings.mouse;
        let engine = &self.layout_manager.layout_engine;
        let tile_frames: Vec<(u32, i32, CGRect)> = if mouse.edge_resize {
            self.iter_active_spaces()
                .flat_map(|space| engine.tiled_windows_at(space))
                .filter_map(|wid| {
                    let window = self.state.windows.window(wid)?;
                    Some((window.info.sys_id?.as_u32(), wid.pid, window.frame_monotonic))
                })
                .collect()
        } else {
            Vec::new()
        };
        let float_strips: Vec<(u32, i32, CGRect)> = if mouse.takeover_float_drags {
            self.state
                .windows
                .iter_windows()
                .filter(|(wid, _)| engine.is_window_floating(*wid))
                .filter_map(|(wid, window)| {
                    let frame = window.frame_monotonic;
                    let strip = CGRect::new(
                        frame.origin,
                        CGSize::new(frame.size.width, FLOAT_STRIP_HEIGHT.min(frame.size.height)),
                    );
                    Some((window.info.sys_id?.as_u32(), wid.pid, strip))
                })
                .collect()
        } else {
            Vec::new()
        };
        let Some(input_tx) = self.communication_manager.input_tx.clone() else {
            return;
        };
        let tables = &mut self.drag_manager.pointer_drags;
        if tile_frames != tables.tile_frames {
            tables.tile_frames = tile_frames.clone();
            _ = input_tx.send(crate::actor::input::Request::SetTileFrames(tile_frames));
        }
        if float_strips != tables.float_strips {
            tables.float_strips = float_strips.clone();
            _ = input_tx.send(crate::actor::input::Request::SetFloatDragStrips(float_strips));
        }
    }
}

impl Reactor {
    /// Whether a drag's new frame is the window server moving the window
    /// rather than the user resizing it (DC-44, `068da05`, `91df77a`).
    ///
    /// A hand resizing a window moves one edge per axis, or both about a fixed
    /// centre; a relocation moves both and the centre with them, or puts the
    /// window off every screen. As a display arrives, macOS moves windows to
    /// where they last were on it -- cascaded, resized, partly off the display
    /// they are still on -- a beat before rift hears of the change, and read
    /// as tile edges those frames moved the splits past the edge of the
    /// screen. Upstream reads no frame change as a resize without a drag
    /// behind it, so this only matters when the button happens to be down;
    /// the frame is laid back by the arrange the drop makes. The display
    /// change's own half, the echoes in the seconds after it (DC-43), is the
    /// display record's.
    pub(super) fn relocated_not_resized(&self, wid: WindowId, old: CGRect, new: CGRect) -> bool {
        let moved_whole = |a0: f64, a1: f64, b0: f64, b1: f64| {
            (b0 - a0).abs() > 0.5
                && (b1 - a1).abs() > 0.5
                && ((b0 + b1) / 2.0 - (a0 + a1) / 2.0).abs() > 8.0
        };
        let off_screen = !self.space_state.screens.is_empty()
            && !self.space_state.screens.iter().any(|screen| {
                let (mid, frame) = (new.mid(), screen.frame);
                mid.x >= frame.origin.x
                    && mid.x <= frame.max().x
                    && mid.y >= frame.origin.y
                    && mid.y <= frame.max().y
            });
        let relocated = moved_whole(old.origin.x, old.max().x, new.origin.x, new.max().x)
            || moved_whole(old.origin.y, old.max().y, new.origin.y, new.max().y)
            || off_screen;
        if relocated {
            crate::sys::trace::act(
                "resize_ignored_relocation",
                &(wid.idx.get(), new.origin.x, new.origin.y),
            );
        }
        relocated
    }
}
