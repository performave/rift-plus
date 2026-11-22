//! A window that will not take the size it is asked for (LE-05 to LE-07).
//!
//! Upstream stops asking a window for a size it refused once. The fork goes
//! further: a size refused twice is the window's minimum, and the layout
//! gives it at least that, so its neighbour gives way instead of being
//! covered. The engine keeps what is learnt (`note_observed_min_size`); this
//! decides when an answer is a refusal, and when it is an app catching up.

use std::time::Duration;

use objc2_core_foundation::{CGRect, CGSize};
use tracing::debug;

use super::{Changes, Presentation, Reactor, TransactionId};
use crate::actor::app::WindowId;
use crate::common::collections::HashMap;

/// How long after the window server last moved windows for a display change a
/// window answering larger than asked is taken for macOS's resize rather than
/// its app refusing the size.
const REFUSAL_AFTER_CHURN: Duration = Duration::from_secs(5);

/// A window's first refusal of a size, by the transaction it answered,
/// waiting for a second write to confirm it.
#[derive(Default)]
pub(super) struct Refusals {
    candidates: HashMap<WindowId, TransactionId>,
}

/// What a frame report says about the write it answers, read before the
/// report settles the write.
pub(super) struct Answer {
    window: WindowId,
    txid: TransactionId,
    asked: CGSize,
    got: CGSize,
}

impl Reactor {
    /// Reads the write a requested frame report answers, if it answers the
    /// one on the books; `judge_answer` decides once the report is applied.
    pub(super) fn read_answer(
        &self,
        wid: WindowId,
        new_frame: CGRect,
        last_seen: Option<TransactionId>,
        requested: bool,
    ) -> Option<Answer> {
        let wsid = self.state.windows.window(wid)?.info.sys_id?;
        let record = self.transaction_manager.store.get(&wsid)?;
        let target = record.target()?;
        let seen = last_seen?;
        if seen != record.txid {
            // A reply to a write rift has since superseded. A refusal dropped
            // here is never seen again -- the app reports no size that does
            // not change -- so the ones that would have been are recorded.
            if exceeds(new_frame.size, target.size) {
                crate::sys::trace::act(
                    "refusal_stale",
                    &serde_json::json!({
                        "wid": wid.idx.get(),
                        "seen": seen.get(),
                        "last_sent": record.txid.get(),
                        "asked": [target.size.width, target.size.height],
                        "got": [new_frame.size.width, new_frame.size.height],
                    }),
                );
            }
            return None;
        }
        // Only the app's own answer counts, but its unrequested report of the
        // same frame under the same transaction is the same answer.
        let _ = requested;
        Some(Answer {
            window: wid,
            txid: seen,
            asked: target.size,
            got: new_frame.size,
        })
    }

    /// Whatever a report says, the window is this size now, so no recorded
    /// minimum may claim it cannot be, and a window that changed size is not
    /// the fixed-size window it was observed to be (LE-07).
    pub(super) fn note_window_size_seen(&mut self, wid: WindowId, size: CGSize) {
        let engine = &mut self.layout_manager.layout_engine;
        engine.relax_observed_min_size(wid, size);
        if engine.note_window_resized(wid, size) {
            debug!(
                ?wid,
                ?size,
                "Window observed as fixed-size has resized; it is not fixed"
            );
        }
    }

    /// A window that would not shrink to its slot is sitting over its
    /// neighbour. Remember the size it insisted on and lay out again, so the
    /// slot grows to fit it and the neighbour gives way instead.
    pub(super) fn judge_answer(&mut self, changes: &mut Changes, answer: Answer) {
        let Answer { window, txid, asked, got } = answer;
        if !exceeds(got, asked) {
            // The app did what it was asked: whatever it answered last time
            // was it catching up.
            self.refusals.candidates.remove(&window);
            return;
        }
        // A "refusal" larger than the display the window is on is not a
        // minimum the app insists on: it is the frame the window still had
        // when the app reported halfway through a move (origin first, size
        // after). Recording it squeezed the neighbour to nothing.
        let space = self.assigned_space_for_window_id(window);
        let fits_display = space
            .and_then(|space| self.space_state.screen_by_space(space))
            .is_none_or(|screen| {
                got.width <= screen.frame.size.width && got.height <= screen.frame.size.height
            });
        // Not while the user is dragging an edge: rift writes a new frame
        // every few milliseconds, and an app that has not caught up answers
        // the size it still has. Nor while the window server is moving
        // windows for a display change: macOS resizes a window it carries to
        // another display, and the answer to rift's write then carries
        // macOS's size.
        let churning = crate::sys::display_churn::since_windows_last_moved()
            .is_some_and(|since| since < REFUSAL_AFTER_CHURN);
        crate::sys::trace::act(
            "refusal",
            &serde_json::json!({
                "wid": window.idx.get(),
                "asked": [asked.width, asked.height],
                "got": [got.width, got.height],
                "fits_display": fits_display,
                "drag_settling": self.is_in_drag(),
                "churning": churning,
            }),
        );
        if !fits_display || self.is_in_drag() || churning {
            return;
        }
        let ask_again = match self.refusals.candidates.get(&window).copied() {
            Some(first) if first != txid => {
                self.refusals.candidates.remove(&window);
                let learnt =
                    self.layout_manager.layout_engine.note_observed_min_size(window, asked, got);
                if learnt {
                    debug!(
                        ?window,
                        ?asked,
                        ?got,
                        "window refused its size twice; treating it as a minimum"
                    );
                }
                learnt
            }
            // The same transaction reported twice is one asking, not two.
            Some(_) => false,
            None => {
                self.refusals.candidates.insert(window, txid);
                // Ask again: the next arrange's write is the second asking
                // the candidate waits for. Clearing the write's target, or
                // the arrange skips it as already refused.
                if let Some(wsid) = self.state.windows.window(window).and_then(|w| w.info.sys_id) {
                    self.transaction_manager.clear_target_for_window(wsid);
                }
                crate::sys::trace::act(
                    "refusal_pending",
                    &serde_json::json!({
                        "wid": window.idx.get(),
                        "asked": [asked.width, asked.height],
                        "got": [got.width, got.height],
                    }),
                );
                true
            }
        };
        if ask_again && let Some(space) = space {
            changes.arrange(Some(space), Presentation::Animated);
        }
    }
}

/// Larger than asked in either dimension, past rounding.
fn exceeds(got: CGSize, asked: CGSize) -> bool {
    got.width > asked.width + 1.0 || got.height > asked.height + 1.0
}
