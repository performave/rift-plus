//! What a display change leaves behind that is not the display record's to
//! put right, because it happens with no display departing or returning --
//! a desktop dragged to another display in Mission Control, a display moved
//! in Settings, a main-display switch -- or because it is about floats, which
//! nothing lays out:
//!
//! - an arrange for a display or desktop the window server has already moved
//!   is held a moment (DC-41);
//! - a float a display change left off screen is brought back (DC-48, DC-49);
//! - a tiled window macOS carries to another display mid-change is sent back,
//!   keeping its leaf (FS-09).
//!
//! The record itself is `display_record` and `display_archive`. Like it,
//! everything here is the fork's, and is off with `restore_display_layouts`.

use std::time::{Duration, Instant};

use objc2_core_foundation::{CGPoint, CGRect, CGSize};
use tracing::{debug, info};

use super::changes::{Changes, Presentation};
use super::{Event, Reactor};
use crate::actor::app::WindowId;
use crate::common::collections::HashMap;
use crate::sys::geometry::CGRectExt;
use crate::sys::screen::{ScreenInfo, SpaceId};
use crate::sys::window_server::{self, WindowServerId};

/// How long an arrange waits for rift to catch up with a display the window
/// server has already moved.
const DISPLAY_DISAGREEMENT_GRACE: Duration = Duration::from_secs(2);

/// When a held arrange is tried again.
const REARRANGE_AFTER_DISPLAY_MOVED: Duration = Duration::from_millis(300);

/// When a desktop that changed display is looked at again: its windows
/// follow the snapshot, and an app may not report the move at all.
const REARRANGE_AFTER_DESKTOP_MOVED: Duration = Duration::from_millis(600);

/// How long after the window server last moved windows for a display change
/// a window it carries to another display is still its doing (FS-09).
const SEND_BACK_AFTER_CHURN: Duration = Duration::from_secs(10);

/// How long after a display change a size report with no drag behind it is
/// an echo rather than the window server relocating the window (DC-43).
const UNREAD_AFTER_DISPLAY_CHANGE: Duration = Duration::from_secs(10);

impl Reactor {
    /// Arrange again after `after`, once: one retry on its way covers every
    /// caller that wants one.
    pub(super) fn schedule_rearrange(&mut self, after: Duration) {
        if self.display_archive.rearrange_scheduled {
            return;
        }
        let Some(sender) = self.communication_manager.events_tx.clone() else {
            // Tests have no event loop; the flag is what they can see.
            #[cfg(test)]
            {
                self.display_archive.rearrange_scheduled = true;
            }
            return;
        };
        use crate::sys::dispatch::DispatchExt;
        self.display_archive.rearrange_scheduled = true;
        dispatchr::queue::main().after_f_s(
            dispatchr::time::Time::new_after(dispatchr::time::Time::NOW, after.as_nanos() as i64),
            sender,
            |sender| sender.send(Event::ArrangeAfterDisplayMoved),
        );
    }

    /// `Event::ArrangeAfterDisplayMoved`: the retry `schedule_rearrange` asked
    /// for.
    pub(super) fn arrange_after_display_moved(&mut self, changes: &mut Changes) {
        self.display_archive.rearrange_scheduled = false;
        changes.arrange(None, Presentation::Force);
        self.rescue_floats_left_off_screen();
    }

    /// A click or a command: what a window moved since has been moved by the
    /// user, not by a display change (FS-09). And a drop or a modifier drag on
    /// a window a departed display left behind claims it for the display it is
    /// on (DC-53); a layout command does the same from
    /// `note_layout_command_for_record`.
    pub(super) fn note_user_input(&mut self, event: &Event) {
        if matches!(event, Event::MouseUp(_) | Event::Command(_)) {
            self.display_archive.last_user_input = Some(crate::sys::trace::now());
        }
        if !self.display_archive_enabled() || self.display_archive.is_empty() {
            return;
        }
        let handled = match event {
            Event::MouseUp(_) => self.drag_manager.actor.source().map(|source| source.window),
            Event::ModifierMouseDown { point, .. } => window_server::get_window_at_point(*point)
                .and_then(|wsid| self.state.windows.tracked_window_id(wsid)),
            _ => None,
        };
        if let Some(wid) = handled {
            self.adopt_displaced_window(wid);
        }
    }

    /// Desktops the window server now lists on a different display than it
    /// did, noted for `rescue_floats_left_off_screen`. Whatever carried one
    /// there -- a monitor plugged in or unplugged, or the user dragging it
    /// between displays in Mission Control -- macOS moved every window on it,
    /// so none of them is where anyone put it.
    pub(super) fn note_desktops_moved(&mut self, now: &HashMap<String, Vec<SpaceId>>) {
        if !self.display_archive_enabled() {
            return;
        }
        let before: HashMap<SpaceId, &String> = self
            .space_state
            .display_space_ids
            .iter()
            .flat_map(|(uuid, spaces)| spaces.iter().map(move |space| (*space, uuid)))
            .collect();
        let at = Instant::now();
        let mut shown_moved = false;
        for (uuid, spaces) in now {
            for space in spaces {
                if before.get(space).is_none_or(|was| *was == uuid) {
                    continue;
                }
                debug!(desktop = space.get(), display = %uuid, "A desktop changed display");
                self.display_archive.desktops_moved.insert(*space, (at, None));
                shown_moved |= self.space_state.screens.iter().any(|s| s.space == Some(*space));
            }
        }
        if shown_moved {
            self.schedule_rearrange(REARRANGE_AFTER_DESKTOP_MOVED);
        }
    }

    /// Whether to hold this arrange of `space` on `screen` (DC-41): laid out
    /// for a display the window server has already moved, or for a desktop it
    /// has already moved to another display, the frames would put windows at
    /// coordinates that belong to no screen, or have macOS move a window that
    /// lands there onto the desktop that screen shows -- left behind, away
    /// from its own (`desktop-to-home-monitor`). The change is on its way to
    /// rift, and its snapshot arranges the desktop for where the display is.
    ///
    /// For a moment only. rift hears of a display change within a fraction of
    /// a second; a disagreement that outlasts the grace is a record that will
    /// not catch up, and holding every arrange for it would leave the display
    /// unmanaged. A held arrange is asked for again shortly, since the change
    /// does not always bring one of its own.
    pub(super) fn arranges_held_for_display_change(&mut self, changes: &Changes) -> Vec<SpaceId> {
        if !self.display_archive_enabled() {
            return Vec::new();
        }
        let asked: Vec<(ScreenInfo, SpaceId)> = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| {
                let space = screen.space?;
                changes.for_space(space).presentation?;
                Some((screen.clone(), space))
            })
            .collect();
        asked
            .into_iter()
            .filter(|(screen, space)| self.arrange_held_for_display_change(screen, *space))
            .map(|(_, space)| space)
            .collect()
    }

    fn arrange_held_for_display_change(&mut self, screen: &ScreenInfo, space: SpaceId) -> bool {
        let id = screen.id.as_u32();
        let desktop_moved_away =
            crate::sys::screen::managed_display_space_ids_opt().is_some_and(|listing| {
                !listing.get(&screen.display_uuid).is_some_and(|l| l.contains(&space))
                    && listing
                        .iter()
                        .any(|(uuid, l)| *uuid != screen.display_uuid && l.contains(&space))
            });
        if !crate::sys::screen::display_moved_under(screen.id, screen.frame) && !desktop_moved_away
        {
            self.display_archive.display_disagreement.remove(&id);
            return false;
        }
        let since = *self
            .display_archive
            .display_disagreement
            .entry(id)
            .or_insert_with(crate::sys::trace::now);
        if since.elapsed() >= DISPLAY_DISAGREEMENT_GRACE {
            crate::sys::trace::act(
                "arrange_apply",
                &serde_json::json!({
                    "space": space,
                    "arranging": "display still disagrees with rift's record",
                }),
            );
            return false;
        }
        crate::sys::trace::act(
            "arrange_apply",
            &serde_json::json!({
                "space": space,
                "skipped": "display moved under this arrange",
            }),
        );
        self.schedule_rearrange(REARRANGE_AFTER_DISPLAY_MOVED);
        true
    }

    /// Floating windows a display change left off screen, brought back onto
    /// the display showing their desktop (DC-48, DC-49).
    ///
    /// rift lays out tiled windows itself; floating ones it leaves where they
    /// are, so nothing else puts these right. Two cases:
    ///
    /// - After a display change, a float almost entirely off screen. macOS
    ///   moves the windows that were on a display when it goes, but not one
    ///   that still has a sliver on a display that stayed: a float that
    ///   straddled onto a monitor, or sat at its edge, is left where it was
    ///   with a few pixels showing. Only in the seconds after the window
    ///   server has moved windows for the change: at any other time a window
    ///   parked off screen is where someone put it.
    /// - On a desktop that changed display, any float not wholly on screen.
    ///   Moving a desktop to another display, macOS places its windows where
    ///   it likes, often hanging off the far edge (2026-09-29: a desktop
    ///   dragged onto the LG in Mission Control put Obsidian at x=2520 of
    ///   2560). None of those frames was chosen by anyone, so a partial
    ///   overhang is as wrong as a total one. Judged when a display shows the
    ///   desktop -- a hidden desktop is not written to -- and for a few
    ///   seconds after, while macOS may still be moving them.
    pub(super) fn rescue_floats_left_off_screen(&mut self) {
        const MOSTLY_GONE: f64 = 0.25;
        const AFTER_CHURN: Duration = Duration::from_secs(10);
        // Shown this long, a moved desktop's windows are where they will stay
        // unless someone moves them, and from then on that someone is the user.
        const MOVED_SETTLE: Duration = Duration::from_secs(3);
        // A desktop moved while hidden keeps its claim until it is shown, but
        // not indefinitely.
        const MOVED_FORGET: Duration = Duration::from_secs(30 * 60);
        // Frames are whole points; a window flush with an edge can read a
        // fraction past it.
        const EDGE_SLACK: f64 = 2.0;

        if !self.display_archive_enabled() {
            return;
        }
        self.display_archive.desktops_moved.retain(|_, (at, shown)| {
            at.elapsed() < MOVED_FORGET && shown.is_none_or(|since| since.elapsed() < MOVED_SETTLE)
        });
        // Mid-change the geometry is about to be wrong, and inside Mission
        // Control windows are not where they will be; a write in either
        // lands somewhere nobody asked for.
        if crate::sys::display_churn::is_active()
            || self.is_mission_control_active()
            || self.refreshes_blocked()
        {
            return;
        }
        let after_churn = crate::sys::display_churn::since_windows_last_moved()
            .is_some_and(|since| since < AFTER_CHURN);
        if !after_churn && self.display_archive.desktops_moved.is_empty() {
            return;
        }
        if crate::sys::event::get_mouse_state() == Some(crate::sys::event::MouseState::Down) {
            // Whatever the pointer is doing, it is not asking rift to move a
            // window; the next look comes with the release.
            return;
        }
        let screens: Vec<(CGRect, SpaceId)> = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| Some((screen.frame, screen.space?)))
            .collect();
        if screens.is_empty() {
            return;
        }
        let now = Instant::now();
        let mut moves: Vec<(WindowId, WindowServerId, CGRect, bool)> = Vec::new();
        for (target_screen, space) in &screens {
            let moved = match self.display_archive.desktops_moved.get_mut(space) {
                Some((_, shown)) => {
                    shown.get_or_insert(now);
                    true
                }
                None => false,
            };
            if !moved && !after_churn {
                continue;
            }
            for wid in self
                .layout_manager
                .layout_engine
                .active_floating_windows_in_workspace(&self.state.windows, *space)
            {
                let Some(wsid) = self.state.windows.window(wid).and_then(|w| w.info.sys_id) else {
                    continue;
                };
                let Some(frame) = window_server::live_window_frame(wsid) else {
                    continue;
                };
                let area = frame.size.width * frame.size.height;
                if area <= 1.0 {
                    continue;
                }
                // Judged against, and brought back onto, the screen showing
                // the window's own desktop. Onto whichever display it shared
                // most with, a frame on the other display carried the window
                // to that display's desktop, away from the windows it belonged
                // with (`commute`: a floating TextEdit moved to the home
                // monitor's desktop).
                let overlap = frame.intersection(target_screen);
                let share = overlap.size.width * overlap.size.height / area;
                let overhangs = frame.origin.x < target_screen.origin.x - EDGE_SLACK
                    || frame.origin.y < target_screen.origin.y - EDGE_SLACK
                    || frame.max().x > target_screen.max().x + EDGE_SLACK
                    || frame.max().y > target_screen.max().y + EDGE_SLACK;
                let rescue = if moved {
                    overhangs
                } else {
                    share < MOSTLY_GONE
                };
                if !rescue {
                    continue;
                }
                let width = frame.size.width.min(target_screen.size.width);
                let height = frame.size.height.min(target_screen.size.height);
                let x = frame.origin.x.clamp(target_screen.origin.x, target_screen.max().x - width);
                let y =
                    frame.origin.y.clamp(target_screen.origin.y, target_screen.max().y - height);
                moves.push((
                    wid,
                    wsid,
                    CGRect::new(CGPoint::new(x, y), CGSize::new(width, height)),
                    moved,
                ));
            }
        }
        for (wid, _wsid, target, desktop_moved) in moves {
            crate::sys::trace::act(
                "float_rescued",
                &serde_json::json!({
                    "window": wid.idx.get(),
                    "to": [target.origin.x, target.origin.y, target.size.width, target.size.height],
                    "desktop_moved": desktop_moved,
                }),
            );
            info!(
                ?wid,
                ?target,
                "A display change left a floating window off screen; brought it back"
            );
            // Stored first: every arrange writes a float's stored frame, and
            // the next one would otherwise put it back off screen.
            if let Some(workspace) = self.state.windows.workspace_for_window(wid) {
                self.layout_manager
                    .layout_engine
                    .store_floating_position(workspace, wid, target);
            }
            if let Some(window) = self.state.windows.window_mut(wid) {
                window.frame_monotonic = target;
            }
            self.write_window_frame(wid, target, false, None);
        }
    }

    /// Whether to keep `wid` where it is in its tree on `owner` and send it
    /// back there, instead of following the window server to `space` on
    /// another display (FS-09).
    ///
    /// A display change carries windows across displays on its own: as an
    /// external became main a TextEdit whose frame now lay in the other
    /// display's half of the arrangement was moved to that display's desktop,
    /// and a window macOS remembers on a monitor goes there a beat after the
    /// monitor's arrival was repaired (`become-main`, `plain-replug`).
    /// Followed, the window left its tree and its slot with it; it is sent
    /// back instead, as the record's aftercare sends a straggler home, and
    /// counted as on its way there so its arrival is accepted. A window rift
    /// is already sending home keeps its leaf too (FS-07).
    ///
    /// Only while the window server says it is still moving windows for the
    /// change, and only for a move nobody asked for: a drop or a command since
    /// may have put the window there on purpose. Not while a departure's
    /// record stands or any record's pass runs -- those own the windows they
    /// move -- and not with the record off, when upstream's own recovery of a
    /// window's place (`4309b11b`) is the one that runs (decision 18).
    pub(super) fn keep_window_home_across_displays(
        &mut self,
        wid: WindowId,
        owner: SpaceId,
        space: SpaceId,
    ) -> bool {
        if !self.display_archive_enabled() {
            return false;
        }
        if self.display_archive.sent_home(wid) == Some(owner) {
            return true;
        }
        let Some(since_churn) = crate::sys::display_churn::since_windows_last_moved()
            .filter(|since| *since < SEND_BACK_AFTER_CHURN)
        else {
            return false;
        };
        if self
            .display_archive
            .last_user_input
            .is_some_and(|input| input.elapsed() < since_churn)
        {
            return false;
        }
        if self
            .display_archive
            .record
            .as_ref()
            .is_some_and(|record| !record.is_arrival() || !record.destination_free())
            || self.display_archive.homing_destination(wid).is_some()
            || self.layout_manager.layout_engine.is_window_floating(wid)
        {
            return false;
        }
        let (here, there) = (self.display_of_space(owner), self.display_of_space(space));
        if here.is_none() || there.is_none() || here == there {
            return false;
        }
        let Some(wsid) = self.state.windows.window(wid).and_then(|w| w.info.sys_id) else {
            return false;
        };
        if !crate::sys::scripting_addition::is_available()
            || !crate::sys::scripting_addition::move_window_to_space(wsid.as_u32(), owner.get())
        {
            return false;
        }
        self.note_window_sent_to_space(wsid);
        self.display_archive.kept_off.insert(wid, (owner, crate::sys::trace::now()));
        info!(
            ?wid,
            from = space.get(),
            home = owner.get(),
            "A display change carried a window to another display; sent it back to its slot"
        );
        crate::sys::trace::act(
            "display_carry_sent_back",
            &(wid.idx.get(), space.get(), owner.get()),
        );
        true
    }

    /// Whether a frame report with no drag behind it is the window server
    /// relocating the window rather than anyone resizing it, and so not to be
    /// put back at once (DC-44). A hand resizing a window moves one edge per
    /// axis, or both about a fixed centre; a relocation moves both and the
    /// centre with them, or puts the window off every screen. As a display
    /// arrives, macOS moves the windows it remembers on it to where they last
    /// were there -- cascaded, resized, partly off the display they are still
    /// on -- a beat before the display change reaches rift. Written back then,
    /// with geometry about to be wrong, a window went onto the other display
    /// as the external became main (`d15c8f9`, reverted). The arrange after
    /// the change settles lays it back; one is asked for in case no change
    /// follows.
    ///
    /// A move that keeps the size is a relocation only when it takes the
    /// window off the screen showing `space`, its desktop. As the main
    /// display leaves, macOS gives the other display the main one's place and
    /// moves every window on it to match, before rift hears of either: by
    /// rift's screens, still those from before, a window that never left its
    /// display now lies on the departing one (`display_churn_abuse`). The
    /// fork followed it there when the window server agreed; upstream asks
    /// for a snapshot to say where it is, and meanwhile wrote it back to its
    /// tile, at coordinates that were about to belong to no display. The
    /// snapshot it asked for, or the arrange asked for here, lays it out once
    /// rift's screens are the window server's again. A move within the
    /// screen is still put straight back, as upstream does.
    pub(super) fn relocated_by_the_window_server(
        &mut self,
        wid: WindowId,
        space: Option<SpaceId>,
        old: CGRect,
        new: CGRect,
    ) -> bool {
        use crate::sys::geometry::SameAs;
        if !self.display_archive_enabled() {
            return false;
        }
        if !old.size.same_as(new.size) {
            // In the seconds after a display change rift's screens are the
            // window server's, and a size report with no drag behind it is an
            // echo -- an app answering a write rift has since taken back, or
            // catching up with one macOS undid -- however it moved. It goes
            // straight back into its tile, which upstream's frame path does
            // for any report without a drag (DC-43); the fork's order, ahead
            // of the relocation, is kept.
            if crate::sys::display_churn::since_display_change()
                .is_some_and(|since| since < UNREAD_AFTER_DISPLAY_CHANGE)
            {
                crate::sys::trace::act(
                    "resize_ignored_after_display_change",
                    &(wid.idx.get(), new.size.width, new.size.height),
                );
                return false;
            }
            // The geometry is the drag path's (`relocated_not_resized`), which
            // names the act.
            if !self.relocated_not_resized(wid, old, new) {
                return false;
            }
        } else {
            let within = |frame: CGRect, point: CGPoint| {
                point.x >= frame.origin.x
                    && point.x <= frame.max().x
                    && point.y >= frame.origin.y
                    && point.y <= frame.max().y
            };
            let carried_off = space
                .and_then(|space| {
                    self.space_state.screens.iter().find(|screen| screen.space == Some(space))
                })
                .is_some_and(|screen| {
                    within(screen.frame, old.mid()) && !within(screen.frame, new.mid())
                });
            if !carried_off {
                return false;
            }
            crate::sys::trace::act(
                "resize_ignored_relocation",
                &(wid.idx.get(), new.origin.x, new.origin.y),
            );
        }
        self.schedule_rearrange(REARRANGE_AFTER_DESKTOP_MOVED);
        true
    }

    /// Tells the spaces actor that `space`, just made through the scripting
    /// addition beside `beside`, is that display's own desktop rather than a
    /// replacement for one it lost (`spaces::Event::SpaceMadeByRift`, DC-52).
    pub(super) fn note_space_made_by_rift(&self, space: SpaceId, beside: SpaceId) {
        let (Some(spaces_tx), Some(display)) = (&self.spaces_tx, self.display_of_space(beside))
        else {
            return;
        };
        spaces_tx.send(crate::actor::spaces::Event::SpaceMadeByRift { space, display });
    }

    /// The display a desktop is on: the screen showing it, else the display
    /// the window server lists it under.
    fn display_of_space(&self, space: SpaceId) -> Option<String> {
        self.space_state
            .screens
            .iter()
            .find(|screen| screen.space == Some(space))
            .map(|screen| screen.display_uuid.clone())
            .or_else(|| {
                self.space_state
                    .display_space_ids
                    .iter()
                    .find(|(_, spaces)| spaces.contains(&space))
                    .map(|(uuid, _)| uuid.clone())
            })
    }
}
