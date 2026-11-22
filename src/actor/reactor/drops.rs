//! The fork's drop rules on upstream's drag model: where a dropped float is
//! left and how a drop that straddles the display seam is finished (DR-10,
//! DR-12).

use objc2_core_foundation::{CGPoint, CGRect};
use tracing::{debug, trace};

use super::Reactor;
use crate::actor::app::{Request, WindowId};
use crate::actor::drag::{DragCommit, DragKind};
use crate::sys::geometry::CGRectExt;
use crate::sys::screen::SpaceId;
use crate::sys::window_server;

/// A float dropped straddling the display seam, watched until it is seen to
/// have stayed or been put right (DR-12).
#[derive(Debug, Clone, Copy)]
pub(super) struct SeamFinish {
    pub(super) window: WindowId,
    pub(super) dropped_at: CGRect,
    pub(super) pointer: Option<CGPoint>,
    /// The placement rift wrote once macOS had moved the drop, if it has.
    pub(super) fitted: Option<CGRect>,
    pub(super) at: std::time::Instant,
    pub(super) attempts: u8,
}

/// A window dropped on a target hanging over the display seam has, as far as
/// the window server is concerned, often already moved to the display it
/// hangs over, and the report of that arrives a beat after the drop, while
/// the arrange that puts it in its new slot is still on its way. Taken at its
/// word, the report tore the window out of the tree it was just dropped into
/// and tiled it on the other display (DR-07). The pin says which desktop the
/// window is on until a report agrees, or the hold runs out.
#[derive(Debug, Clone, Copy)]
pub(super) struct DropPin {
    pub(super) window: WindowId,
    pub(super) space: SpaceId,
    until: std::time::Instant,
    /// A report has disagreed since the drop: the next that agrees is the
    /// window landing.
    disagreed: bool,
}

impl DropPin {
    /// How long a drop's arrange is given to land before the window server is
    /// believed again.
    const HOLD: std::time::Duration = std::time::Duration::from_millis(1500);
}

impl SeamFinish {
    /// How long after the drop the placement is checked, and re-asserted.
    const SETTLE: std::time::Duration = std::time::Duration::from_millis(250);
    /// How far the window may drift from the drop before rift reads it as
    /// relocated rather than settled.
    const TOLERANCE: f64 = 12.0;
}

impl Reactor {
    /// Where a dropped float is: the window server's frame, which a drag
    /// whose reports were silenced or lagged has not told rift about, then
    /// rift's own record. A drop is an observation, not an intent (DR-10):
    /// storing a stale frame made the drop's arrange put the float back out
    /// of the user's hands. Rift's own moves are their own record.
    pub(super) fn dropped_float_frame(
        &self,
        commit: &DragCommit,
        kind: Option<DragKind>,
    ) -> CGRect {
        let source = &commit.source;
        if kind == Some(DragKind::ModifierMove) {
            return source.last_frame;
        }
        let window = self.state.windows.window(source.window);
        window
            .and_then(|w| w.info.sys_id)
            .and_then(window_server::live_window_frame)
            .filter(|frame| frame.size.width > 0.0 && frame.size.height > 0.0)
            .or_else(|| window.map(|w| w.frame_monotonic))
            .unwrap_or(source.last_frame)
    }

    /// Watches a float dropped straddling the display seam (DR-12).
    ///
    /// macOS does not let a *programmatically* moved window rest across the
    /// seam ("Displays have Separate Spaces"); it relocates it to a display of
    /// its own choosing, the float "snapping" on release. A window-server drag
    /// is exempt and may rest overhanging the seam, clipped, so the drop is
    /// watched rather than corrected: only if the window is moved away from
    /// where it was let go does `assert_seam_finish` place it, onto the
    /// display under the pointer.
    pub(super) fn watch_seam_drop(&mut self, window: WindowId, dropped_at: CGRect) {
        let pointer = window_server::current_cursor_location().ok();
        let screens: Vec<CGRect> =
            self.space_state.screens.iter().map(|screen| screen.frame).collect();
        if seam_fitted(&screens, pointer, dropped_at).is_some() {
            trace!(?window, ?dropped_at, "watching a seam-straddling drop");
            self.drag_manager.pointer_drags.seam_finish = Some(SeamFinish {
                window,
                dropped_at,
                pointer,
                fitted: None,
                at: crate::sys::trace::now(),
                attempts: 0,
            });
        }
    }

    /// Checks a watched seam drop once it has had time to settle, after any
    /// event (DR-12). The placement rift writes races the system's
    /// relocation, and the loser is overwritten; a frame fully on one display
    /// is never relocated, so asserting it once more is final.
    pub(super) fn assert_seam_finish(&mut self) {
        let Some(finish) = self.drag_manager.pointer_drags.seam_finish else {
            return;
        };
        // A finish belongs to a float: tiled again, the arrange owns the
        // frame, and a surviving watch would read the tile's write as the
        // system relocating the drop. And a new drag supersedes it outright:
        // re-asserting an old drop's frame mid-drag yanked the window out of
        // the user's hand.
        if !self.layout_manager.layout_engine.is_window_floating(finish.window)
            || self.is_in_drag()
            || crate::sys::event::get_mouse_state() == Some(crate::sys::event::MouseState::Down)
        {
            self.drag_manager.pointer_drags.seam_finish = None;
            return;
        }
        let now = crate::sys::trace::now();
        if now.saturating_duration_since(finish.at) < SeamFinish::SETTLE {
            return;
        }
        let Some(window) = self.state.windows.window(finish.window) else {
            self.drag_manager.pointer_drags.seam_finish = None;
            return;
        };
        // The server, not rift's record: the relocation's report trails rift's
        // last write and the transaction gate discards it.
        let observed = window
            .info
            .sys_id
            .and_then(window_server::live_window_frame)
            .unwrap_or(window.frame_monotonic);
        let wsid = window.info.sys_id;
        let screens: Vec<CGRect> =
            self.space_state.screens.iter().map(|screen| screen.frame).collect();
        let target = match finish.fitted {
            None => {
                let moved = (observed.origin.x - finish.dropped_at.origin.x).abs()
                    + (observed.origin.y - finish.dropped_at.origin.y).abs()
                    > SeamFinish::TOLERANCE;
                let fitted = moved
                    .then(|| seam_fitted(&screens, finish.pointer, finish.dropped_at))
                    .flatten();
                let Some(fitted) = fitted else {
                    // Left where the user put it: macOS allowed the overhang.
                    self.drag_manager.pointer_drags.seam_finish = None;
                    return;
                };
                debug!(
                    window = ?finish.window,
                    dropped_at = ?finish.dropped_at,
                    ?observed,
                    ?fitted,
                    "seam drop was relocated; placing it deterministically"
                );
                fitted
            }
            Some(fitted) => {
                // Landed means resting on the landing display and no other,
                // not pixel equality: the system adjusts a placement by a pixel
                // or two, and chasing that would burn the attempts for nothing.
                let display_of = |point: CGPoint| screens.iter().position(|s| s.contains(point));
                let foreign_overlap = screens.iter().any(|screen| {
                    if screen.contains(fitted.mid()) {
                        return false;
                    }
                    let i = screen.intersection(&observed);
                    i.size.width > 1.0 && i.size.height > 1.0
                });
                if (!foreign_overlap && display_of(observed.mid()) == display_of(fitted.mid()))
                    || finish.attempts >= 2
                {
                    self.drag_manager.pointer_drags.seam_finish = None;
                    return;
                }
                debug!(window = ?finish.window, ?fitted, ?observed, "re-asserting a seam finish");
                fitted
            }
        };
        // The relocation may have handed the window to the other display's
        // desktop, even one not shown; a frame write alone cannot carry it
        // back, so it is put on the landing display's desktop first.
        let landing = self
            .screen_for_point(target.mid())
            .and_then(|screen| screen.space)
            .filter(|space| self.is_space_active(*space));
        if let (Some(wsid), Some(space)) = (wsid, landing)
            && window_server::window_space(wsid) != Some(space)
            && crate::sys::scripting_addition::move_window_to_space(wsid.as_u32(), space.get())
        {
            self.note_window_sent_to_space(wsid);
        }
        let transaction = match wsid {
            Some(wsid) => self.transaction_manager.begin(wsid, target),
            None => Default::default(),
        };
        if let Some(app) = self.app_manager.apps.get(&finish.window.pid) {
            _ = app.handle.send(Request::set_window_frame(
                finish.window,
                target,
                transaction,
                true,
            ));
        }
        self.drag_manager.pointer_drags.seam_finish = Some(SeamFinish {
            fitted: Some(target),
            at: now,
            attempts: finish.attempts + 1,
            ..finish
        });
    }
}

/// Where a frame that would rest straddling the display seam should be
/// finished instead: fully clear of every display but the one under the
/// pointer (falling back to the display holding most of the frame), nudged
/// the shortest distance that gets it there. `None` when the frame already
/// rests on a single display -- hanging off an edge into empty space is
/// legal; only overlapping a second display is not.
pub(crate) fn seam_fitted(
    screens: &[CGRect],
    pointer: Option<CGPoint>,
    frame: CGRect,
) -> Option<CGRect> {
    let overlap_area = |screen: &CGRect, frame: &CGRect| {
        let i = screen.intersection(frame);
        if i.size.width > 1.0 && i.size.height > 1.0 {
            i.size.width * i.size.height
        } else {
            0.0
        }
    };
    let landing =
        pointer
            .and_then(|p| screens.iter().copied().find(|s| s.contains(p)))
            .or_else(|| {
                screens
                    .iter()
                    .copied()
                    .max_by(|a, b| overlap_area(a, &frame).total_cmp(&overlap_area(b, &frame)))
                    .filter(|screen| overlap_area(screen, &frame) > 0.0)
            })?;
    let straddles = screens
        .iter()
        .any(|other| *other != landing && overlap_area(other, &frame) > 0.0);
    if !straddles {
        return None;
    }
    let mut fitted = frame;
    for other in screens {
        if *other == landing || overlap_area(other, &fitted) == 0.0 {
            continue;
        }
        // Push targets land inside the landing display's span on that axis,
        // not merely past the other display's edge: display frames can have a
        // gap between them, and a frame left in the gap is still relocated.
        let targets = [
            ((other.origin.x + other.size.width).max(landing.origin.x), true),
            (
                other.origin.x.min(landing.origin.x + landing.size.width) - fitted.size.width,
                true,
            ),
            ((other.origin.y + other.size.height).max(landing.origin.y), false),
            (
                other.origin.y.min(landing.origin.y + landing.size.height) - fitted.size.height,
                false,
            ),
        ];
        let distance = |(target, horizontal): &(f64, bool)| {
            (target
                - if *horizontal {
                    fitted.origin.x
                } else {
                    fitted.origin.y
                })
            .abs()
        };
        if let Some(&(target, horizontal)) =
            targets.iter().min_by(|a, b| distance(a).total_cmp(&distance(b)))
        {
            if horizontal {
                fitted.origin.x = target;
            } else {
                fitted.origin.y = target;
            }
        }
    }
    Some(fitted)
}

impl Reactor {
    /// While the user drags a float, the float's own move and resize
    /// notifications are stopped at the source (DR-11). An app that animates
    /// the drag itself (Warp's tab bar) posts one per animation frame, and
    /// running its accessibility bridge mid-gesture glitched the drag: the
    /// window snapped back to where the drag began. Evaluated after every
    /// event, so however the drag ends the next event restores them.
    pub(super) fn sync_drag_notification_silence(&mut self) {
        let target = self
            .drag_manager
            .actor
            .source()
            .filter(|_| self.drag_manager.actor.kind() == Some(DragKind::NativeMove))
            .map(|source| source.window)
            .filter(|wid| self.layout_manager.layout_engine.is_window_floating(*wid));
        let current = self.drag_manager.pointer_drags.silenced;
        if target == current {
            return;
        }
        if let Some(previous) = current
            && let Some(app) = self.app_manager.apps.get(&previous.pid)
        {
            _ = app.handle.send(Request::SetDragNotificationSilence(previous, false));
        }
        if let Some(wid) = target
            && let Some(app) = self.app_manager.apps.get(&wid.pid)
        {
            _ = app.handle.send(Request::SetDragNotificationSilence(wid, true));
        }
        self.drag_manager.pointer_drags.silenced = target;
    }

    /// While the user drags a float across the display seam, keeps its
    /// desktop matched to the display holding most of it (DR-11). macOS
    /// relocates a window whose position has left its desktop's display; for
    /// an app animating its own drag that is a fight over the seam, position
    /// bounced and re-asserted. A bare desktop move has no position in it, so
    /// matching the desktop as the window crosses removes the trigger without
    /// touching the drag.
    pub(super) fn sync_dragged_float_space(&mut self) {
        const EVERY: std::time::Duration = std::time::Duration::from_millis(100);
        let Some(source) = self.drag_manager.actor.source() else {
            return;
        };
        if self.drag_manager.actor.kind() != Some(DragKind::NativeMove)
            || !self.layout_manager.layout_engine.is_window_floating(source.window)
        {
            return;
        }
        let now = crate::sys::trace::now();
        if self
            .drag_manager
            .pointer_drags
            .space_synced_at
            .is_some_and(|at| now.saturating_duration_since(at) < EVERY)
        {
            return;
        }
        self.drag_manager.pointer_drags.space_synced_at = Some(now);
        let Some(wsid) = self.state.windows.window(source.window).and_then(|w| w.info.sys_id)
        else {
            return;
        };
        let Some(live) = window_server::live_window_frame(wsid) else {
            return;
        };
        let majority = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| {
                let space = screen.space?;
                let i = screen.frame.intersection(&live);
                (i.size.width > 1.0 && i.size.height > 1.0)
                    .then_some((space, i.size.width * i.size.height))
            })
            .max_by(|a, b| a.1.total_cmp(&b.1))
            .map(|(space, _)| space);
        let Some(space) = majority.filter(|space| self.is_space_active(*space)) else {
            return;
        };
        if window_server::window_space(wsid) == Some(space) {
            return;
        }
        if crate::sys::scripting_addition::move_window_to_space(wsid.as_u32(), space.get()) {
            debug!(window = ?source.window, ?space, "matching a dragged float's desktop to its display");
            self.note_window_sent_to_space(wsid);
            crate::sys::trace::act("drag_space_sync", &(wsid.as_u32(), space.get()));
        }
    }

    /// The window server hands a dragged window to the display under the
    /// pointer before the app reports the first frame with the button down:
    /// the desktop change is the first rift hears of the drag (DR-09). A
    /// window that changes desktop while the button is down is taken to be in
    /// the user's hand and held as a drag, rather than re-tiled on the new
    /// display under the cursor; the drop decides where it belongs. Returns
    /// whether it is held.
    pub(super) fn hold_if_dragged_across_spaces(
        &mut self,
        wid: WindowId,
        target: crate::sys::screen::SpaceId,
    ) -> bool {
        if self.is_in_drag()
            || crate::sys::event::get_mouse_state() != Some(crate::sys::event::MouseState::Down)
            || !self.can_start_drag(wid)
        {
            return false;
        }
        let Some(assigned) = self.assigned_space_for_window_id(wid) else {
            return false;
        };
        if assigned == target || !self.is_space_active(assigned) {
            return false;
        }
        let Some(frame) = self.state.windows.window(wid).map(|w| w.frame_monotonic) else {
            return false;
        };
        debug!(
            ?wid,
            ?assigned,
            ?target,
            "window changed desktop with the button down; holding it until the drop"
        );
        self.begin_native_drag(wid, frame, frame, Some(assigned), Some(target));
        true
    }

    /// Defers an inventory of every app while a drag is in flight (DR-14). A
    /// drag across the display seam makes the window server send a space
    /// snapshot per flip, and each asked for a census of every app: about
    /// eleven a second for the whole drag. Returns whether it was deferred.
    pub(super) fn defer_inventories_during_drag(&mut self) -> bool {
        if !self.is_in_drag() {
            return false;
        }
        self.drag_manager.pointer_drags.inventories_owed = true;
        true
    }

    /// After a drag, the one inventory it owes, and the other per-event
    /// upkeep of the fork's drags.
    pub(super) fn after_drag_event(&mut self) {
        self.release_drop_pin_if_landed();
        self.sync_drag_notification_silence();
        self.sync_drop_overlay();
        self.assert_seam_finish();
        if !self.is_in_drag()
            && std::mem::take(&mut self.drag_manager.pointer_drags.inventories_owed)
        {
            self.request_window_inventories();
        }
    }

    /// Pins a window just dropped on a target in `space`'s tree there.
    pub(super) fn pin_drop(&mut self, window: WindowId, space: SpaceId) {
        self.drag_manager.pointer_drags.drop_pin = Some(DropPin {
            window,
            space,
            until: crate::sys::trace::now() + DropPin::HOLD,
            disagreed: false,
        });
    }

    /// Whether a report putting `window` on `space` is the stale one a drop
    /// pin holds off. One that agrees with the pin, or comes after the hold,
    /// lets it go.
    pub(super) fn drop_pin_holds(&mut self, window: WindowId, space: SpaceId) -> bool {
        let Some(pin) = self.drag_manager.pointer_drags.drop_pin else {
            return false;
        };
        if pin.window != window {
            return false;
        }
        if pin.space == space || crate::sys::trace::now() >= pin.until {
            self.drag_manager.pointer_drags.drop_pin = None;
            return false;
        }
        debug!(?window, pinned = ?pin.space, reported = ?space, "a dropped window's stale desktop report is held off");
        self.drag_manager.pointer_drags.drop_pin = Some(DropPin { disagreed: true, ..pin });
        true
    }

    /// Lets a drop pin go once the window server has the window where it
    /// was dropped, or the hold has run out.
    fn release_drop_pin_if_landed(&mut self) {
        let Some(pin) = self.drag_manager.pointer_drags.drop_pin else {
            return;
        };
        if (pin.disagreed && self.state.windows.native_space(pin.window) == Some(pin.space))
            || crate::sys::trace::now() >= pin.until
        {
            self.drag_manager.pointer_drags.drop_pin = None;
        }
    }

    /// Whether the fork's glass overlay draws the drop (decision 9): it is
    /// on, its actor runs, and the system has `NSGlassEffectView` (UI-04).
    fn glass_overlay(&self) -> bool {
        self.config.settings.ui.drop_overlay.enabled
            && self.communication_manager.drop_overlay_tx.is_some()
            && crate::ui::drop_overlay::glass_available()
    }

    /// Whether the glass overlay is showing a drop.
    #[cfg(test)]
    pub(super) fn drop_overlay_shown(&self) -> bool {
        self.drag_manager.pointer_drags.overlay.is_some()
    }

    /// Keeps the drop feedback in step with the drag, after every event
    /// (UI-01, UI-02).
    ///
    /// The glass overlay shows exactly while a validated drop is pending:
    /// every way a drag can end other than a drop -- a participant destroyed,
    /// Mission Control opening, the window crossing to another desktop -- ends
    /// it somewhere that knows nothing about the overlay, so reconciling here
    /// means none of them can strand it on screen. It is aimed at the region
    /// the drop will use, the whole target or the part of it the window will
    /// occupy after a split, on the target's display, and re-aimed only when
    /// that changes. Upstream's own preview stands in when the glass cannot
    /// be shown; with both on, two would draw.
    pub(super) fn sync_drop_overlay(&mut self) {
        let glass = self.glass_overlay();
        let drag_drop = self.config.settings.drag_drop;
        let upstream_preview = drag_drop.enabled && drag_drop.preview && !glass;
        if self.drag_manager.preview_enabled != upstream_preview {
            self.drag_manager.preview_enabled = upstream_preview;
            if upstream_preview {
                self.drag_manager.sync_preview();
            } else {
                self.drag_manager.release_preview();
            }
        }
        let aim =
            glass
                .then(|| self.drag_manager.actor.preview_target())
                .flatten()
                .and_then(|target| {
                    let screen = self
                        .space_state
                        .screen_by_space(target.intent.space)
                        .map(|screen| screen.frame)
                        .or_else(|| {
                            self.screen_for_point(target.preview_area.mid())
                                .map(|screen| screen.frame)
                        })?;
                    Some((screen, target.preview_area))
                });
        if aim == self.drag_manager.pointer_drags.overlay {
            return;
        }
        self.drag_manager.pointer_drags.overlay = aim;
        let Some(tx) = &self.communication_manager.drop_overlay_tx else {
            return;
        };
        tx.send(match aim {
            Some((screen, region)) => crate::actor::drop_overlay::Event::Aim { screen, region },
            None => crate::actor::drop_overlay::Event::Hide,
        });
    }

    /// One flight-recorder line per release, in the fork's shape: the drag
    /// session it ended, the drop it made and where the window was filed. A
    /// release with no drag behind it says so too, which is the second,
    /// empty line a drag-drop harness counts per release.
    pub(super) fn note_drop(&self, commit: Option<&DragCommit>, final_space: Option<SpaceId>) {
        if !crate::sys::trace::is_recording() {
            return;
        }
        crate::sys::trace::act(
            "drop",
            &serde_json::json!({
                "held": null,
                "session": commit.map(|c| (
                    c.source.window.idx.get(),
                    c.source.origin_space,
                    c.source.current_space,
                    true,
                )),
                "pending_swap": commit.and_then(|c| {
                    c.target.map(|t| (c.source.window.idx.get(), t.intent.window.idx.get()))
                }),
                "final_space": final_space,
                "passes": u8::from(commit.is_some()),
            }),
        );
    }

    /// Flight-recorder note for a frame report the user may be dragging:
    /// which path handled it and what rift believed about the window then.
    /// Drags that silently produce no drop are invisible in the ring
    /// otherwise.
    pub(super) fn note_frame_change(
        &self,
        wid: WindowId,
        mouse: Option<crate::sys::event::MouseState>,
        branch: &str,
    ) {
        if !crate::sys::trace::is_recording()
            || (mouse != Some(crate::sys::event::MouseState::Down) && !self.is_in_drag())
        {
            return;
        }
        crate::sys::trace::act(
            "frame_change",
            &serde_json::json!({
                "wid": wid.idx.get(),
                "branch": branch,
                "mouse": mouse,
                "assigned": self.assigned_space_for_window_id(wid),
                "mission_control": self.is_mission_control_active(),
                "kind": self.drag_manager.actor.kind().map(|kind| format!("{kind:?}")),
                "in_drag": self.drag_manager.actor.source().map(|s| s.window.idx.get()),
            }),
        );
    }
}
