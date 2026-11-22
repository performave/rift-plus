//! The fork's drop rules on upstream's drag model: where a dropped float is
//! left and how a drop that straddles the display seam is finished (DR-10,
//! DR-12).

use objc2_core_foundation::{CGPoint, CGRect};
use tracing::{debug, trace};

use super::Reactor;
use crate::actor::app::{Request, WindowId};
use crate::actor::drag::{DragCommit, DragKind};
use crate::sys::geometry::CGRectExt;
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
