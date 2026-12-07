//! Keeps a display's layout while the display is away, and puts it back when
//! the display returns.
//!
//! macOS does two things when a display disconnects — unplug, sleep, lid close,
//! a mode change that re-enumerates it — that between them lose a layout
//! entirely:
//!
//! 1. The display's space is destroyed, and the display gets a *brand-new*
//!    space id when it comes back. Layouts are keyed by space id, so the old
//!    tree is orphaned and the new space starts from nothing.
//! 2. Every window on it is moved to whichever display survived, and nothing
//!    ever moves them back.
//!
//! The archive answers both. When a display departs, its layout is snapshotted
//! (the same serialization the master file uses, kept in memory) together with
//! the windows that were on it. What happens to those windows meanwhile is
//! `displaced_windows`. The default, `"spaces"`, leaves them on their own
//! desktops: when the departed display was the main one macOS carries its
//! desktops over to the survivor, trees and all, and they are simply shown
//! there; a desktop macOS destroyed instead has its windows join the
//! survivor's tree as one cluster. `"float"` sends them onto the survivor's
//! own desktop as floats, and `"tile"` clusters them into its tree. When a
//! display with the same UUID reappears, the old space's workspaces are
//! remapped onto the new space id, the exiled windows are moved home through
//! the scripting addition, and once they have landed the snapshot is restored
//! onto the new space. Anything that never lands — closed in the meantime, or
//! no scripting addition — is simply left out.

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use dispatchr::queue;
use dispatchr::time::Time;
use tracing::{debug, info, warn};

use super::changes::{Changes, Presentation};
use super::{Event, Reactor};
use crate::actor::app::WindowId;
use crate::common::collections::{HashMap, HashSet};
use crate::common::config::{DisplacedWindows, LayoutMode};
use crate::layout_engine::{RestoreRequest, RestoreScope, RestoreSource};
use crate::model::display_archive::{
    SavedArchivedDisplay, SavedDisplayArchive, SavedExiledWindow, SavedRecordedDisplay,
};
use crate::sys::dispatch::DispatchExt;
use crate::sys::screen::{ScreenInfo, SpaceId};
use crate::sys::scripting_addition;
use crate::sys::window_server::WindowServerId;

/// How long to wait for exiled windows to arrive on the returned display
/// before restoring the layout with whatever has landed.
const HOMING_DEADLINE: Duration = Duration::from_secs(3);

/// How long a pre-churn snapshot stays usable. A display change is seen
/// within a second or two of the window server starting to move windows.
const PRE_CHURN_TTL: Duration = Duration::from_secs(10);

/// How long without a window leaving its tree ends a churn. The window server
/// moves a display's windows within a few hundred milliseconds of each other;
/// a leave after this long is the start of another churn, and the snapshot the
/// last one took describes a state that is no longer the one before this one.
const CHURN_BURST_GAP: Duration = Duration::from_secs(3);

/// How long a window sent back off an unknown display counts as on its way
/// home -- long enough for the window server to report it arriving.
const KEPT_OFF_IN_FLIGHT: Duration = Duration::from_secs(10);

/// How long after the window server last moved windows for a display change
/// a desktop going missing is still its doing rather than the user's.
///
/// It goes on reaping desktops well after the event that announced the change
/// has been handled: 3.6s for a desktop rift had just made, 11.3s for one of
/// the survivor's own that it decided was spare. Erring long costs a record
/// entry for a desktop the user destroyed in the same half-minute, which the
/// next settle clears up; erring short throws the whole record away.
const REAP_AFTER_CHURN: Duration = Duration::from_secs(30);

#[derive(Default)]
pub(super) struct DisplayArchive {
    entries: HashMap<String, ArchivedDisplay>,
    /// The layout as it was just before the window server started moving
    /// windows between spaces on its own. See `capture_pre_churn_layout`.
    pre_churn: Option<PreChurn>,
    /// Spaces mode: where everything was at departure, reconciled at
    /// return. See `display_record`.
    pub(super) record: Option<super::display_record::DisplayRecord>,
    /// Desktops rift made that could not be destroyed yet because a display
    /// was still showing them, with when they were first tried.
    pub(super) retiring: Vec<(SpaceId, Instant)>,
    /// Desktops macOS minted for a display change that nothing claimed, with
    /// when they were noted: destroyed once empty, unshown and not their
    /// display's only desktop. See `retire_litter`.
    pub(super) litter: Vec<(SpaceId, Instant)>,
    /// The last record's layout, kept after its return for
    /// `RestoreDepartureLayout`.
    pub(super) last_departure: Option<super::display_record::DepartureSnapshot>,
    /// Where the last return decided each window belonged, kept for the few
    /// seconds the window server may still be moving them. See `AFTERCARE`.
    pub(super) aftercare: Option<super::display_record::Aftercare>,
    /// Windows a standing record sent back off a display it does not know,
    /// with where and when. See `keep_record_window_off_an_unknown_display`.
    pub(super) kept_off: HashMap<WindowId, (SpaceId, Instant)>,
    /// The displays as the window server last reported them whole — every
    /// screen showing a desktop, every managed display one of the screens.
    /// Mid-reshuffle it reports neither: a screen with no desktop, or the
    /// desktops filed under a display that is no screen at all. A record is
    /// taken from this, never from a report like that. See
    /// `note_display_set`.
    pub(super) whole_displays: Option<Vec<super::display_record::RecordedDisplay>>,
    /// Displays a record gave up waiting for, as they were recorded, by
    /// uuid. The record lets them go so the rest can be put back; the display
    /// coming back after all is then a return, not an arrival. See
    /// `revive_given_up_display`.
    pub(super) given_up: HashMap<String, super::display_record::RecordedDisplay>,
    /// The displays and desktops of the last report, whole or not. A desktop
    /// first listed in a report whose displays differ from these was minted
    /// by macOS for that change. See `note_minted_desktops`.
    pub(super) last_listing: Option<(BTreeSet<String>, HashSet<SpaceId>)>,
    /// Every desktop any report has listed. Desktop ids are never reused, so
    /// one listed before is not minted, however many reports it was missing
    /// from in between.
    pub(super) ever_listed: HashSet<SpaceId>,
    /// The name the window server last gave every desktop it has listed.
    /// Ids are never reused within a session, so a desktop's name is still
    /// here once it is gone, which is when the record wants it.
    pub(super) desktop_names: HashMap<SpaceId, crate::sys::screen::DesktopName>,
    /// The Mac has woken since the record was last settled: Dock may have
    /// gone to sleep before carrying the settle out, so the first whole
    /// display report after a wake runs it again.
    pub(super) recheck_after_wake: bool,
    /// Desktops that changed display, with when, and since when one has been
    /// shown: their floats are put on screen (DC-49, `display_change`).
    pub(super) desktops_moved: HashMap<SpaceId, (Instant, Option<Instant>)>,
    /// An `ArrangeAfterDisplayMoved` is on its way.
    pub(super) rearrange_scheduled: bool,
    /// Since when each display has disagreed with rift's record of it, for an
    /// arrange held while it does (DC-41).
    pub(super) display_disagreement: HashMap<u32, Instant>,
    /// The user's last click or command: a window moved since then was moved
    /// on purpose (FS-09).
    pub(super) last_user_input: Option<Instant>,
}

/// The window server starts moving windows the moment a display goes, and
/// its reports (and the AX frame notifications that follow) reach the reactor
/// before the display change itself does: by the time a display is seen to
/// have departed, rift has already re-homed some of its windows — and some
/// of the *survivor's* windows, which macOS merges into the departed
/// display's space — and pulled them out of their trees. So the first
/// cross-space removal that no drag and no rift move accounts for is taken
/// as the start of a churn, and the layout is snapshotted before it happens.
/// If a display change follows within the TTL, that snapshot is the one
/// worth keeping.
pub(super) struct PreChurn {
    pub(super) layout: String,
    /// The windows of every space, in layout order, as the trees had them.
    pub(super) members: HashMap<SpaceId, Vec<WindowId>>,
    /// The layout mode of every space's workspaces, in order.
    pub(super) modes: HashMap<SpaceId, Vec<LayoutMode>>,
    /// Which desktop every tracked window was on, tree or no tree.
    ///
    /// `members` can only speak for desktops the workspace manager has
    /// initialised, which in practice means desktops that have been shown.
    /// A window on a desktop rift has never shown is in no tree, is reported
    /// as tiled because it is not in the floating set either, and was simply
    /// absent from the departure record -- so a churn had nothing to put it
    /// back with and it stayed wherever macOS had merged it. Seen in the
    /// guest: a record of three windows where the display set held five,
    /// naming the two it had missed.
    pub(super) homes: HashMap<WindowId, SpaceId>,
    taken: Instant,
    /// When a window last left its tree while this snapshot stood. A churn
    /// is a burst, and a leave after `CHURN_BURST_GAP` of quiet starts the
    /// next one, which needs a snapshot of its own.
    last_leave: Instant,
    /// Kept past the TTL: the display set went incoherent after this was
    /// taken and has not come back whole since, so the display change that
    /// consumes it is still to come — after a sleep, possibly. See
    /// `note_display_set`.
    pinned: bool,
}

pub(super) struct ArchivedDisplay {
    /// The space the display showed when it departed. Kept current through
    /// remaps so the return trip knows which workspaces to move.
    space: SpaceId,
    /// `LayoutEngine::snapshot_current_layout` at departure, before any of the
    /// display's windows were touched.
    snapshot: String,
    /// The windows that were on the display, in layout order.
    windows: Vec<ExiledWindow>,
    /// Set once the displaced windows have been arranged on the surviving
    /// display, so the arrangement is not redone on every later snapshot.
    settled: bool,
    /// Where the windows were sent when another display took over this
    /// display's space. See `evict_from_taken_over_space`.
    parked_on: Option<SpaceId>,
    /// A survivor whose own space macOS destroyed when it inherited a departed
    /// display's: its layout waits here until that display is back, because
    /// only then does the survivor get a space of its own again.
    waiting_for: Option<String>,
    /// The display's desktops when it departed. What it comes back with
    /// beyond these — the survivor's own desktops, kept or made while the
    /// display was away, that macOS filed with it — goes back to the
    /// survivor; and a window of this display that turns up on a desktop
    /// outside these while it is away has been moved there by the user.
    desktops: Vec<SpaceId>,
    homing: Option<Homing>,
}

#[derive(Clone)]
struct ExiledWindow {
    wid: WindowId,
    wsid: Option<WindowServerId>,
    /// The user's own float/tile choice before it was overridden to float.
    user_floating: Option<bool>,
    was_tiled: bool,
}

struct Homing {
    space: SpaceId,
    /// The space the snapshot has the layout under.
    from: SpaceId,
    /// Windows asked to move home, each with the space it was sent to, that
    /// the window server has not yet reported there.
    waiting: HashMap<WindowId, SpaceId>,
    started: Instant,
}

impl DisplayArchive {
    pub(super) fn is_empty(&self) -> bool { self.entries.is_empty() && self.record.is_none() }

    pub(super) fn has(&self, display_uuid: &str) -> bool { self.entries.contains_key(display_uuid) }

    pub(super) fn is_homing(&self, display_uuid: &str) -> bool {
        self.entries.get(display_uuid).is_some_and(|entry| entry.homing.is_some())
    }

    /// The space `wid` has been sent home to and not yet reported on, if
    /// it is one of the windows a returned display is waiting for.
    pub(super) fn homing_destination(&self, wid: WindowId) -> Option<SpaceId> {
        self.entries
            .values()
            .filter_map(|entry| entry.homing.as_ref())
            .find_map(|homing| homing.waiting.get(&wid).copied())
            .or_else(|| self.record.as_ref().and_then(|record| record.destination(wid)))
            .or_else(|| self.aftercare.as_ref().and_then(|aftercare| aftercare.destination(wid)))
            .or_else(|| {
                self.kept_off
                    .get(&wid)
                    .filter(|(_, at)| at.elapsed() <= KEPT_OFF_IN_FLIGHT)
                    .map(|(space, _)| *space)
            })
    }

    /// Where rift has sent `wid` home with the scripting addition and not yet
    /// seen it arrive, with nothing to restore its slot after: aftercare's
    /// send, or one back off a display the record does not know. A return
    /// pass's windows are not among them. The pass waits until rift has them
    /// where it sent them and then restores their trees, so they are left to
    /// follow the window server meanwhile; held, a window still on the way
    /// counted as arrived and the pass ended before any had.
    pub(super) fn sent_home(&self, wid: WindowId) -> Option<SpaceId> {
        self.aftercare
            .as_ref()
            .and_then(|aftercare| aftercare.destination(wid))
            .or_else(|| {
                self.kept_off
                    .get(&wid)
                    .filter(|(_, at)| at.elapsed() <= KEPT_OFF_IN_FLIGHT)
                    .map(|(space, _)| *space)
            })
    }

    /// A stay-behind archive is only actionable once the display it waits
    /// for is back on screen.
    fn is_ready(&self, display_uuid: &str, screens: &[ScreenInfo]) -> bool {
        self.entries
            .get(display_uuid)
            .and_then(|entry| entry.waiting_for.as_deref())
            .is_none_or(|waited| screens.iter().any(|screen| screen.display_uuid == waited))
    }

    /// The snapshot from before the churn under way, if one is. A churn is a
    /// burst: a snapshot three quiet seconds past its last window leaving
    /// belongs to one that is over, whoever asks. A departure seconds after a
    /// plug moves the display's desktop whole -- no window leaves a tree, so
    /// nothing retakes the snapshot -- and it recorded the order from before
    /// the plug's own window moves: Safari back in the slot it had left. A
    /// pinned snapshot is kept regardless; it is waiting for the display
    /// change that consumes it.
    #[cfg(test)]
    pub(super) fn clear_pre_churn_for_test(&mut self) { self.pre_churn = None; }

    pub(super) fn fresh_pre_churn(&self) -> Option<&PreChurn> {
        self.pre_churn.as_ref().filter(|pre| {
            pre.pinned
                || (pre.taken.elapsed() < PRE_CHURN_TTL
                    && pre.last_leave.elapsed() < CHURN_BURST_GAP)
        })
    }

    /// When the window server was last seen starting to move windows between
    /// spaces on its own, if that is still recent enough to matter.
    #[cfg(test)]
    pub(super) fn churn_began(&self) -> Option<Instant> {
        self.fresh_pre_churn().map(|pre| pre.taken)
    }

    #[cfg(test)]
    pub(super) fn backdate_pre_churn(&mut self, by: Duration) {
        if let Some(pre) = self.pre_churn.as_mut() {
            pre.taken -= by;
            pre.last_leave -= by;
        }
    }

    fn any_homing(&self) -> bool { self.entries.values().any(|entry| entry.homing.is_some()) }

    #[cfg(test)]
    pub(super) fn record(&self) -> Option<&super::display_record::DisplayRecord> {
        self.record.as_ref()
    }

    #[cfg(test)]
    pub(super) fn record_mut(&mut self) -> Option<&mut super::display_record::DisplayRecord> {
        self.record.as_mut()
    }
}

/// Fallback `cgdisplay-N` ids are not identities: N is reassigned on every
/// reconnect, so a layout filed under one could never be found again.
fn is_stable_display_uuid(uuid: &str) -> bool { !uuid.starts_with("cgdisplay-") }

impl Reactor {
    /// `restore_display_layouts`, in the workspace mode the record has been
    /// checked under. Shared workspaces want to own where a desktop's tree
    /// lives after an unplug as much as the record does, so with `mode =
    /// "global"` the record is off and upstream's balancing places workspaces
    /// instead (docs/upstream-sync.md, the standing decision).
    pub(super) fn display_archive_enabled(&self) -> bool {
        if !self.config.settings.restore_display_layouts {
            return false;
        }
        if self.config.virtual_workspaces.mode == crate::common::config::WorkspaceMode::Global {
            static WARNED: std::sync::atomic::AtomicBool =
                std::sync::atomic::AtomicBool::new(false);
            if !WARNED.swap(true, std::sync::atomic::Ordering::Relaxed) {
                warn!(
                    "restore_display_layouts is ignored with virtual_workspaces.mode = \"global\": \
                     shared workspaces are placed by display instead"
                );
            }
            return false;
        }
        true
    }

    /// An explicit command or drop on a displaced window while its display is
    /// away is a claim on it for the display it is on: it is no longer sent
    /// back on replug, and the display it is on takes it along wherever that
    /// display's own windows go. Automatic changes — macOS moving frames,
    /// rift reflowing — never adopt anything; only this is called for them.
    pub(super) fn adopt_displaced_window(&mut self, wid: WindowId) {
        let Some(from) = self
            .display_archive
            .entries
            .iter()
            .find(|(_, entry)| {
                entry.homing.is_none() && entry.windows.iter().any(|window| window.wid == wid)
            })
            .map(|(uuid, _)| uuid.clone())
        else {
            return;
        };
        let shown_on = self.assigned_space_for_window_id(wid).and_then(|space| {
            self.space_state
                .screens
                .iter()
                .find(|screen| screen.space == Some(space))
                .map(|screen| screen.display_uuid.clone())
        });
        if shown_on.as_deref() == Some(from.as_str()) {
            // Its own display is back on screen; nothing to claim.
            return;
        }
        let Some(state) = self.state.windows.window(wid) else {
            return;
        };
        let adopted = ExiledWindow {
            wid,
            wsid: state.info.sys_id,
            user_floating: self.state.windows.user_floating(wid),
            was_tiled: !self.layout_manager.layout_engine.is_window_floating(wid),
        };
        if let Some(entry) = self.display_archive.entries.get_mut(&from) {
            entry.windows.retain(|window| window.wid != wid);
        }
        // A display whose own space is gone takes the window along when it
        // gets a new one; a display whose space is alive simply keeps it.
        if let Some(uuid) = shown_on.as_deref()
            && let Some(entry) = self.display_archive.entries.get_mut(uuid)
        {
            entry.windows.retain(|window| window.wid != wid);
            entry.windows.push(adopted);
        }
        info!(?wid, from = %from, to = ?shown_on, "Displaced window adopted by the display it was handled on");
    }

    /// Called from the layout-event sink just before a window leaves its
    /// tree for another space without a drag. See `PreChurn`.
    pub(super) fn capture_pre_churn_layout(&mut self) {
        if !self.display_archive_enabled() || self.is_in_drag() {
            return;
        }
        // Within a burst the first snapshot stands -- the leaves after it are
        // the churn -- and each leave extends it. After a quiet spell the old
        // one is no longer fresh (see `fresh_pre_churn`), and this leave
        // starts another churn with a snapshot of its own.
        if self.display_archive.fresh_pre_churn().is_some()
            && let Some(pre) = self.display_archive.pre_churn.as_mut()
        {
            pre.last_leave = crate::sys::trace::now();
            return;
        }
        let engine = &mut self.layout_manager.layout_engine;
        let spaces = engine.workspaces().initialized_spaces();
        let members: HashMap<SpaceId, Vec<WindowId>> = spaces
            .iter()
            .map(|space| (*space, engine.windows_on_space_in_layout_order(*space)))
            .collect();
        let modes: HashMap<SpaceId, Vec<LayoutMode>> = spaces
            .iter()
            .map(|space| (*space, engine.layout_modes_on_space(*space)))
            .collect();
        let layout = engine.snapshot_current_layout(&self.state.windows);
        // Taken here rather than at departure: from the moment this snapshot
        // is taken the window server is moving windows between desktops, so
        // anything read later describes the churn rather than what preceded
        // it. This is the last reading of where things were.
        //
        // Rift's own assignment first, which upstream's quarantine holds still
        // while the displays change: this is also taken at the snapshot that
        // reports the change, and by then a live reading describes the churn.
        let tracked: Vec<WindowId> =
            self.state.windows.iter_windows().map(|(wid, _)| wid).collect();
        let homes: HashMap<WindowId, SpaceId> = tracked
            .into_iter()
            .filter_map(|wid| {
                let home = self
                    .assigned_space_for_window_id(wid)
                    .or_else(|| self.best_space_for_window_id(wid))?;
                Some((wid, home))
            })
            .collect();
        crate::sys::trace::act("pre_churn", &members.len());
        self.display_archive.pre_churn = Some(PreChurn {
            layout,
            members,
            modes,
            homes,
            taken: crate::sys::trace::now(),
            last_leave: crate::sys::trace::now(),
            pinned: false,
        });
    }

    /// The windows on `space`: those in its trees and floats now, plus any
    /// the last authoritative snapshot placed there that the churn has
    /// already moved away. Tree order first.
    fn windows_belonging_to_space(&self, space: SpaceId) -> Vec<ExiledWindow> {
        let engine = &self.layout_manager.layout_engine;
        let mut wids = engine.windows_on_space_in_layout_order(space);
        if let Some(pre) = self.display_archive.fresh_pre_churn() {
            // The churn moves windows both ways: this space's own out, and
            // the other display's in. A window the snapshot had on some
            // other space is one the churn brought here — the survivor's,
            // merged into a visitor's desktop — and is not this space's to
            // archive or to bring back later.
            wids.retain(|wid| {
                !pre.members
                    .iter()
                    .any(|(other, members)| *other != space && members.contains(wid))
            });
            if let Some(members) = pre.members.get(&space) {
                let carried: Vec<WindowId> =
                    members.iter().copied().filter(|wid| !wids.contains(wid)).collect();
                wids.extend(carried);
            }
        }
        wids.into_iter()
            .filter_map(|wid| {
                let state = self.state.windows.window(wid)?;
                Some(ExiledWindow {
                    wid,
                    wsid: state.info.sys_id,
                    user_floating: self.state.windows.user_floating(wid),
                    was_tiled: !engine.is_window_floating(wid),
                })
            })
            .collect()
    }

    /// The layout to archive for a space that is going away: the pre-churn
    /// snapshot if there is a fresh one, else the layout as it is now.
    fn snapshot_for_departure(&mut self, _space: SpaceId) -> anyhow::Result<String> {
        if let Some(pre) = self.display_archive.fresh_pre_churn() {
            return Ok(pre.layout.clone());
        }
        Ok(self.layout_manager.layout_engine.snapshot_current_layout(&self.state.windows))
    }

    /// Every authoritative snapshot passes through here, after any departure
    /// in it has been dealt with. One that reports the displays whole is
    /// remembered as the state a record can be taken from. One that does not
    /// is the window server mid-reshuffle — a lid closing, a display half
    /// gone — and the display change that ends it may only arrive after a
    /// sleep: the pre-churn snapshot in hand (taken now if there is none) is
    /// pinned until the displays are whole again, so the record still gets
    /// the trees from before the reshuffle.
    pub(super) fn note_display_set(
        &mut self,
        changes: &mut Changes,
        screens: &[ScreenInfo],
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        // Every report, whole or not: macOS mints its desktops mid-reshuffle,
        // when the report is at its least coherent, and a desktop seen only
        // then is exactly the one worth telling apart later.
        let churning = crate::sys::display_churn::since_windows_last_moved()
            .is_some_and(|since| since < REAP_AFTER_CHURN);
        if let Some(record) = self.display_archive.record.as_mut() {
            record.note_listed(display_space_ids.values().flatten().copied(), churning);
        }
        self.note_minted_desktops(screens, display_space_ids);
        // The desktops and the displays come from different places —
        // SkyLight lists the first, the display list the second — and an
        // unplug parts them: SkyLight hands the departing display's desktops
        // to the survivor a moment before the display list has lost the
        // display. Caught then, the two halves contradict each other, and
        // the record they make has the survivor owning a desktop that is
        // really the departing display's — which the return then dutifully
        // drags there. So a display still showing a desktop SkyLight has
        // already filed under another display means the reshuffle is under
        // way, whatever the display list says.
        let whole = !screens.is_empty()
            && screens.iter().all(|screen| {
                screen.space.is_some_and(|shown| {
                    display_space_ids.iter().all(|(uuid, desktops)| {
                        *uuid == screen.display_uuid || !desktops.contains(&shown)
                    })
                })
            })
            && display_space_ids
                .keys()
                .all(|uuid| screens.iter().any(|screen| &screen.display_uuid == uuid));
        if whole {
            self.forget_desktops_destroyed_while_away(screens, display_space_ids);
            self.display_archive.whole_displays = Some(
                screens
                    .iter()
                    .map(|screen| super::display_record::RecordedDisplay {
                        uuid: screen.display_uuid.clone(),
                        // SkyLight not listing this display at all is not
                        // the contradiction rejected above — nothing else
                        // claims what it shows — so the display list stands
                        // in, as it does when SkyLight answers nothing.
                        desktops: display_space_ids
                            .get(&screen.display_uuid)
                            .cloned()
                            .unwrap_or_else(|| screen.space.into_iter().collect()),
                        shown: screen.space,
                    })
                    .collect(),
            );
            if let Some(pre) = self.display_archive.pre_churn.as_mut() {
                pre.pinned = false;
            }
            self.keep_record_windows_off_unknown_displays();
            if self.display_archive.recheck_after_wake
                && self
                    .display_archive
                    .record
                    .as_ref()
                    .is_some_and(|record| record.destination_free())
            {
                self.display_archive.recheck_after_wake = false;
                self.settle_after_departure(changes, screens);
            }
            return;
        }
        if self.display_archive.fresh_pre_churn().is_none() {
            self.capture_pre_churn_layout();
        }
        if let Some(pre) = self.display_archive.pre_churn.as_mut() {
            if !pre.pinned {
                crate::sys::trace::act("pre_churn_pinned", &pre.members.len());
            }
            pre.pinned = true;
        }
    }

    /// Notes as litter every desktop macOS minted for a display change: the
    /// ones first listed in a report whose displays differ from the last
    /// report's. Nobody makes a desktop in the instant a display comes or
    /// goes; rift's own stand-ins are made in answer to that report and
    /// listed in a later one. `retire_litter` destroys each once it is empty,
    /// unshown and not its display's only desktop.
    ///
    /// Whatever the change. This used to be noted only on an arrival with one
    /// display already here, so the two blank desktops macOS gave the laptop
    /// when a second monitor joined the first were left for the user to
    /// delete by hand.
    fn note_minted_desktops(
        &mut self,
        screens: &[ScreenInfo],
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        let displays: BTreeSet<String> = display_space_ids
            .keys()
            .cloned()
            .chain(screens.iter().map(|screen| screen.display_uuid.clone()))
            .collect();
        let listed: HashSet<SpaceId> = display_space_ids.values().flatten().copied().collect();
        let previous =
            self.display_archive.last_listing.replace((displays.clone(), listed.clone()));
        let ever_listed = std::mem::take(&mut self.display_archive.ever_listed);
        self.display_archive.ever_listed =
            ever_listed.iter().copied().chain(listed.iter().copied()).collect();
        let Some((previous_displays, previous_listed)) = previous else {
            return;
        };
        if previous_displays == displays || previous_listed.is_empty() {
            return;
        }
        // Listed before -- in any report, not only the last -- is not minted:
        // a departing display's desktop can drop out of one report and be
        // listed under the survivor in the next.
        let mut minted: Vec<SpaceId> = listed
            .into_iter()
            .filter(|space| !previous_listed.contains(space) && !ever_listed.contains(space))
            .collect();
        minted.sort();
        for space in minted {
            self.note_litter(space);
        }
    }

    /// A desktop in the last whole report and not in this one, with the same
    /// displays on screen and no reshuffle under way, is gone for good: the
    /// user destroyed it, or macOS did on its own. The record forgets it
    /// (see `DisplayRecord::forget_destroyed_desktop`), or else the next
    /// settle — the one after a wake included — takes a desktop the user
    /// removed for one macOS destroyed, makes another in its place, sends
    /// windows the user had put elsewhere onto it and reorders around it.
    /// A made desktop Dock never got to list is not in the last whole report
    /// and is not forgotten here, so that settle still makes it again.
    fn forget_desktops_destroyed_while_away(
        &mut self,
        screens: &[ScreenInfo],
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        if crate::sys::display_churn::is_active() {
            return;
        }
        // The churn flag above is cleared by the event that reports the new
        // display set, but the window server is not finished then: it reaps
        // desktops of its own accord for seconds afterwards — an empty one,
        // and a freshly made one whose windows have not arrived yet. Reading
        // that as the user destroying a desktop forgets the record, and the
        // desktop rift made to hold the merged windows, moments after the
        // departure that took it — so there is nothing left to put back when
        // the display returns. Ask the window server itself instead.
        if crate::sys::display_churn::since_windows_last_moved()
            .is_some_and(|since| since < REAP_AFTER_CHURN)
        {
            return;
        }
        let Some(previous) = self.display_archive.whole_displays.as_ref() else {
            return;
        };
        let same_displays = previous.len() == screens.len()
            && previous.iter().all(|d| screens.iter().any(|s| s.display_uuid == d.uuid));
        if !same_displays {
            return;
        }
        let listed: HashSet<SpaceId> = display_space_ids.values().flatten().copied().collect();
        let gone: Vec<SpaceId> = previous
            .iter()
            .flat_map(|d| d.desktops.iter().copied())
            .filter(|s| !listed.contains(s))
            .collect();
        if gone.is_empty() {
            return;
        }
        let Some(record) = self.display_archive.record.as_mut() else {
            return;
        };
        if !record.destination_free() {
            return;
        }
        for space in gone {
            let (forgotten, windows) = record.forget_destroyed_desktop(space);
            if forgotten.is_empty() {
                continue;
            }
            info!(
                desktop = space.get(),
                forgotten = ?forgotten.iter().map(|s| s.get()).collect::<Vec<_>>(),
                windows = windows.len(),
                "A desktop was destroyed while a display is away; the record forgets it, and its windows are filed wherever they next turn up"
            );
            crate::sys::trace::act("record_forget", &(space.get(), windows.len()));
        }
    }

    /// Called with the new display set before the engine forgets the displays
    /// missing from it. Archives each departed display's layout and readies
    /// its windows for life on the surviving display.
    pub(super) fn archive_departed_displays(
        &mut self,
        changes: &mut Changes,
        departed: Vec<(String, SpaceId)>,
        active_displays: &[String],
        screens: &[ScreenInfo],
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        if !self.display_archive_enabled() {
            return;
        }
        if self.config.settings.displaced_windows == DisplacedWindows::Spaces {
            let departed: Vec<String> = departed
                .into_iter()
                .map(|(uuid, _)| uuid)
                .filter(|uuid| is_stable_display_uuid(uuid))
                .collect();
            if !departed.is_empty() {
                self.record_departure(departed, active_displays);
                self.settle_after_departure(changes, screens);
            }
            self.display_archive.pre_churn = None;
            return;
        }
        for (uuid, space) in departed {
            if !is_stable_display_uuid(&uuid) {
                continue;
            }
            // macOS does not destroy the *main* display's space when that
            // display goes: it migrates the space, layout and all, onto a
            // surviving display, and parks that display's own space behind
            // it. Nothing has moved, so nothing is displaced by the
            // reassignment below; the eviction in `archive_display` is what
            // handles it.
            let taken_over_by = screens
                .iter()
                .find(|screen| screen.space == Some(space))
                .map(|screen| screen.display_uuid.clone());
            if let Some(survivor) = &taken_over_by {
                self.archive_survivors_lost_space(survivor, &uuid, display_space_ids);
            }
            self.archive_display(uuid, space, taken_over_by, display_space_ids);
        }
        // Whatever was captured has served its purpose; the next churn gets
        // its own.
        self.display_archive.pre_churn = None;
    }

    fn archive_display(
        &mut self,
        uuid: String,
        space: SpaceId,
        taken_over_by: Option<String>,
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        // The survivor's own windows may already have been merged into this
        // space by the takeover, and the survivor's archive (made just
        // before) holds them. They are its, not this display's: claimed here
        // too, the return trip would carry them off to the other display.
        let claimed: HashSet<WindowId> = self
            .display_archive
            .entries
            .iter()
            .filter(|(other, _)| **other != uuid)
            .flat_map(|(_, entry)| entry.windows.iter().map(|window| window.wid))
            .collect();
        let mut windows = self.windows_belonging_to_space(space);
        windows.retain(|window| !claimed.contains(&window.wid));

        if let Some(existing) = self.display_archive.entries.get_mut(&uuid) {
            // The display left again mid-return. The snapshot from its first
            // departure is the layout the user actually built; what is on the
            // new space now is at best a partial restore of it. Keep the old
            // snapshot, but track the space it now lives under and any windows
            // that did make it home so they are brought back next time too.
            existing.space = space;
            existing.homing = None;
            existing.settled = false;
            existing.parked_on = None;
            existing.waiting_for = None;
            existing.desktops =
                self.space_state.display_space_ids.get(&uuid).cloned().unwrap_or_default();
            for window in windows {
                if !existing.windows.iter().any(|known| known.wid == window.wid) {
                    existing.windows.push(window);
                }
            }
            match taken_over_by {
                None => self.displace_archived_windows(&uuid),
                Some(survivor) => {
                    self.evict_from_taken_over_space(&uuid, space, &survivor, display_space_ids)
                }
            }
            return;
        }

        let snapshot = match self.snapshot_for_departure(space) {
            Ok(snapshot) => snapshot,
            Err(error) => {
                warn!(display = %uuid, space = space.get(), %error, "Could not snapshot the display's layout; it will not be restored");
                return;
            }
        };
        info!(
            display = %uuid,
            space = space.get(),
            windows = ?windows.iter().map(|window| (window.wid, window.was_tiled)).collect::<Vec<_>>(),
            "Display departed; archived its layout"
        );
        self.display_archive.entries.insert(uuid.clone(), ArchivedDisplay {
            space,
            snapshot,
            windows,
            settled: false,
            parked_on: None,
            waiting_for: None,
            desktops: self.space_state.display_space_ids.get(&uuid).cloned().unwrap_or_default(),
            homing: None,
        });
        match taken_over_by {
            None => self.displace_archived_windows(&uuid),
            Some(survivor) => {
                self.evict_from_taken_over_space(&uuid, space, &survivor, display_space_ids)
            }
        }
    }

    /// When the survivor inherits the departed display's space, macOS
    /// destroys the survivor's own space outright and merges its windows
    /// into the inherited one — so they would ride back to the other display
    /// on replug. Archive the survivor's layout under the survivor's own
    /// UUID, to be restored onto whatever space it is given once the departed
    /// display has taken its space back.
    ///
    /// Nothing is done meanwhile, on purpose. The window server is what
    /// reshuffles the desktops on both unplug and replug, and everything rift
    /// did in between — a desktop of its own for the survivor, windows moved
    /// back mid-churn — it undid or moved along with the visitors on replug,
    /// while every desktop operation asked of Dock during the reshuffle was a
    /// chance to take Dock down. One pass at replug, once the topology is
    /// quiet, puts everything where it belongs.
    fn archive_survivors_lost_space(
        &mut self,
        survivor: &str,
        departed: &str,
        new_display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        if self.display_archive.entries.contains_key(survivor) {
            return;
        }
        // macOS destroys the survivor's *first* desktop in the takeover, not
        // necessarily the one it is showing; any others it had are carried
        // along behind the visitors. Every desktop that was the survivor's
        // and is now listed nowhere is gone; the one shown is preferred when
        // several are, and the rest are noted, since one entry per display
        // is all the archive holds.
        let shown = self
            .space_state
            .screens
            .iter()
            .find(|screen| screen.display_uuid == survivor)
            .and_then(|screen| screen.space);
        let still_listed = |space: &SpaceId| {
            new_display_space_ids.values().flatten().any(|listed| listed == space)
        };
        let mut vanished: Vec<SpaceId> = self
            .space_state
            .display_space_ids
            .get(survivor)
            .into_iter()
            .flatten()
            .copied()
            .chain(shown)
            .filter(|space| !still_listed(space))
            .collect();
        vanished.dedup();
        let Some(lost) = shown
            .filter(|space| vanished.contains(space))
            .or_else(|| vanished.first().copied())
        else {
            return;
        };
        if vanished.len() > 1 {
            warn!(
                %survivor,
                ?vanished,
                kept = lost.get(),
                "Several of the survivor's desktops were destroyed; only one is archived"
            );
        }
        let windows = self.windows_belonging_to_space(lost);

        let snapshot = match self.snapshot_for_departure(lost) {
            Ok(snapshot) => snapshot,
            Err(error) => {
                warn!(%survivor, space = lost.get(), %error, "Could not snapshot the survivor's layout");
                return;
            }
        };
        info!(
            %survivor,
            %departed,
            lost_space = lost.get(),
            windows = ?windows.iter().map(|window| window.wid).collect::<Vec<_>>(),
            "Survivor's own space was destroyed by the takeover; archived its layout until the other display is back"
        );
        self.display_archive.entries.insert(survivor.to_string(), ArchivedDisplay {
            space: lost,
            snapshot,
            windows,
            settled: true,
            parked_on: None,
            waiting_for: Some(departed.to_string()),
            desktops: self.space_state.display_space_ids.get(survivor).cloned().unwrap_or_default(),
            homing: None,
        });
    }

    /// Each display's desktops as the window server lists them now, falling
    /// back to the last snapshot. The snapshot can be a reshuffle behind —
    /// listing a desktop destroyed a moment ago, or not yet the one just made
    /// — and asking Dock to move a desktop it no longer knows took Dock down.
    pub(super) fn display_space_ids_now(&self) -> HashMap<String, Vec<SpaceId>> {
        let mut now = self.space_state.display_space_ids.clone();
        now.extend(crate::sys::screen::managed_display_space_ids());
        now
    }

    /// The space a surviving display should go back to when it has been
    /// handed a departed display's space: one of its own, never one that
    /// came along from the departed display. macOS moves *all* of the
    /// departed display's desktops to the survivor, and by the time the
    /// takeover is seen the survivor's "last user space" may already be the
    /// one it was handed, so the departed display's own space list (from the
    /// snapshot before this one) is what tells the two apart. The survivor's
    /// previous user space is preferred; failing that, any space that was
    /// its own.
    pub(super) fn takeover_parking_space(
        &self,
        survivor: &str,
        departed: &str,
        taken_over: SpaceId,
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) -> Option<SpaceId> {
        let departed_spaces =
            self.space_state.display_space_ids.get(departed).cloned().unwrap_or_default();
        let own: Vec<SpaceId> = display_space_ids
            .get(survivor)?
            .iter()
            .copied()
            .filter(|space| *space != taken_over && !departed_spaces.contains(space))
            .collect();
        self.layout_manager
            .layout_engine
            .last_space_for_display_uuid(survivor)
            .filter(|space| own.contains(space))
            .or_else(|| own.first().copied())
    }

    /// Another display has inherited the departed display's space, tree and
    /// all, squeezed onto its screen. In `spaces` mode that is the point:
    /// the desktop keeps its windows and its tree, laid out for the screen
    /// it is on, and the snapshot puts the ratios back on return. In `float`
    /// mode it is the one thing the archive exists to prevent: send the
    /// departed display's windows to the survivor's own space as floats and
    /// switch the survivor back to it, so it shows the layout it had with
    /// the visitors floating over it. Both moves need the scripting
    /// addition; without it the takeover is left as macOS made it.
    fn evict_from_taken_over_space(
        &mut self,
        uuid: &str,
        taken_over: SpaceId,
        survivor: &str,
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        match self.config.settings.displaced_windows {
            DisplacedWindows::Float => {}
            DisplacedWindows::Spaces => {
                info!(
                    display = %uuid,
                    %survivor,
                    taken_over = taken_over.get(),
                    "Space taken over by another display; its desktops stay as they are until it is back"
                );
                return;
            }
            DisplacedWindows::Tile => return,
        }
        let Some(parking) =
            self.takeover_parking_space(survivor, uuid, taken_over, display_space_ids)
        else {
            debug!(display = %uuid, %survivor, "Space taken over, but the survivor has no space of its own to go back to");
            return;
        };
        if !scripting_addition::is_available() {
            warn!(
                display = %uuid,
                %survivor,
                "Space taken over by another display; moving its windows aside needs the scripting addition"
            );
            return;
        }
        let Some(entry) = self.display_archive.entries.get_mut(uuid) else {
            return;
        };
        let mut moved = 0usize;
        let mut sent = Vec::new();
        for window in &entry.windows {
            let Some(wsid) = window.wsid else {
                continue;
            };
            if scripting_addition::move_window_to_space(wsid.as_u32(), parking.get()) {
                moved += 1;
                sent.push(wsid);
            }
        }
        entry.parked_on = Some(parking);
        for wsid in sent {
            self.note_window_sent_to_space(wsid);
        }
        info!(
            display = %uuid,
            %survivor,
            taken_over = taken_over.get(),
            parking = parking.get(),
            moved,
            "Space taken over by another display; parked its windows on the survivor's own space"
        );
        self.displace_archived_windows(uuid);
        if !scripting_addition::focus_space(parking.get()) {
            warn!(
                parking = parking.get(),
                "Could not switch the surviving display back to its own space"
            );
        }
    }

    /// Prepare a departed display's windows for the surviving display. In
    /// float mode this happens before they are reassigned: flagging them
    /// floating now means the reassignment projects them as floats, and the
    /// user-level override keeps app rules from tiling them back.
    fn displace_archived_windows(&mut self, uuid: &str) {
        if self.config.settings.displaced_windows != DisplacedWindows::Float {
            return;
        }
        let Some(entry) = self.display_archive.entries.get(uuid) else {
            return;
        };
        let tiled: Vec<WindowId> = entry
            .windows
            .iter()
            .filter(|window| window.was_tiled)
            .map(|window| window.wid)
            .collect();
        for wid in tiled {
            self.state.windows.set_user_floating(wid, true);
            self.layout_manager.layout_engine.mark_window_floating(wid);
        }
    }

    /// After a snapshot has been reconciled: in tile mode, gather each
    /// departed display's windows into one cluster of the tree they landed
    /// in, once they have all landed. The same in spaces mode, for windows
    /// whose desktop macOS destroyed: ones still on their own desktop are
    /// still assigned to the archived space, so they never get here.
    pub(super) fn settle_displaced_windows(&mut self) {
        if self.display_archive.is_empty()
            || self.config.settings.displaced_windows == DisplacedWindows::Float
        {
            return;
        }
        let uuids: Vec<String> = self
            .display_archive
            .entries
            .iter()
            .filter(|(_, entry)| !entry.settled && entry.homing.is_none())
            .map(|(uuid, _)| uuid.clone())
            .collect();
        for uuid in uuids {
            let entry = &self.display_archive.entries[&uuid];
            // A window set aside -- minimised, hidden, in native fullscreen --
            // is left out of the clustering: it moves leaves by taking them out
            // and adding them again, and a leaf added again takes part, which
            // would give a minimised window a tile.
            let tiled: Vec<WindowId> = entry
                .windows
                .iter()
                .filter(|window| window.was_tiled)
                .map(|window| window.wid)
                .filter(|wid| {
                    self.state.windows.window(*wid).is_some()
                        && !self.state.windows.is_temporarily_unavailable(*wid)
                })
                .collect();
            let destinations: HashSet<SpaceId> =
                tiled.iter().filter_map(|wid| self.assigned_space_for_window_id(*wid)).collect();
            if destinations.contains(&entry.space) {
                // Not everything has been reassigned off the dead space yet.
                continue;
            }
            for space in destinations {
                self.layout_manager.layout_engine.cluster_windows_after_selection(space, &tiled);
            }
            if let Some(entry) = self.display_archive.entries.get_mut(&uuid) {
                entry.settled = true;
            }
        }
    }

    /// Called once the current screens are known and the engine's
    /// display→space map is up to date. Starts the return trip for every
    /// archived display that is on screen again.
    pub(super) fn begin_display_homing(&mut self, changes: &mut Changes) {
        self.retire_made_desktops();
        self.reconcile_record(changes);
        if self.display_archive.is_empty() {
            return;
        }
        let on_screen: Vec<(String, SpaceId)> = self
            .space_state
            .screens
            .iter()
            .filter_map(|screen| Some((screen.display_uuid.clone(), screen.space?)))
            .collect();
        // Whatever else a display is waiting on, desktops of its own that
        // went with another display come back as soon as it is on screen.
        for (uuid, _) in &on_screen {
            if self.display_archive.has(uuid) {
                self.reclaim_stray_desktops(uuid);
            }
        }
        let returned: Vec<(String, SpaceId)> = on_screen
            .into_iter()
            .filter(|(uuid, _)| {
                self.display_archive.has(uuid)
                    && !self.display_archive.is_homing(uuid)
                    && self.display_archive.is_ready(uuid, &self.space_state.screens)
            })
            .collect();
        for (uuid, shown) in returned {
            // A display with several desktops can come back showing a
            // different one than it left on. The layout belongs on the desktop
            // it was built on, so if that space still exists on the display
            // the windows go there and the display is switched to it.
            let target = self.homing_target(&uuid, shown);
            self.home_display(changes, &uuid, target);
            // Whether the return trip is still in flight or was over at once
            // (nothing to move), the display belongs on the desktop its
            // layout lives on, not on whatever macOS handed it.
            if target != shown && !scripting_addition::focus_space(target.get()) {
                warn!(display = %uuid, space = target.get(), "Could not switch the returned display to its restored desktop");
            }
        }
    }

    /// Whatever a returning display comes back with beyond the desktops it
    /// left with is the survivor's — desktops it kept through the takeover,
    /// or made while the display was away — that macOS filed with the
    /// visitors and took along. Send them back, in order, behind the desktop
    /// the survivor is showing; the windows on them come along.
    fn reclaim_stray_desktops(&mut self, uuid: &str) {
        let Some(entry) = self.display_archive.entries.get(uuid) else {
            return;
        };
        // Only a departed display come back has strays; a survivor's entry
        // lists the desktops it lost, and everything it shows now is new.
        if entry.waiting_for.is_some() {
            return;
        }
        let listed = self.display_space_ids_now().remove(uuid).unwrap_or_default();
        let strays: Vec<SpaceId> =
            listed.into_iter().filter(|space| !entry.desktops.contains(space)).collect();
        if strays.is_empty() {
            return;
        }
        // The survivor: the display waiting for this one, else whichever
        // other display is on screen.
        let survivor = self
            .display_archive
            .entries
            .iter()
            .find(|(_, other)| other.waiting_for.as_deref() == Some(uuid))
            .map(|(other, _)| other.clone())
            .or_else(|| {
                self.space_state
                    .screens
                    .iter()
                    .find(|screen| screen.display_uuid != uuid)
                    .map(|screen| screen.display_uuid.clone())
            });
        let Some(anchor) = survivor.and_then(|survivor| {
            self.space_state
                .screens
                .iter()
                .find(|screen| screen.display_uuid == survivor)
                .and_then(|screen| screen.space)
        }) else {
            debug!(display = %uuid, ?strays, "Stray desktops, but no other display to send them to");
            return;
        };
        if !scripting_addition::is_available() {
            warn!(display = %uuid, ?strays, "The other display's desktops came back with this one; sending them back needs the scripting addition");
            return;
        }
        let mut previous = anchor;
        for space in strays {
            if scripting_addition::move_space_after_space(space.get(), previous.get(), false) {
                info!(display = %uuid, desktop = space.get(), "Sent a desktop back to the display it belongs to");
                previous = space;
            } else {
                warn!(display = %uuid, desktop = space.get(), "Could not send a desktop back");
            }
        }
    }

    /// A window of a departed display has turned up on a desktop that was
    /// not that display's: the user moved it there — Mission Control, a
    /// drag — while the display was away. It is theirs to place; the return
    /// trip must not take it back. (rift's own moves happen under homing,
    /// which is skipped here; and the survivor's windows, merged into the
    /// visitors' desktops by the takeover, are held by an entry that waits
    /// for another display, also skipped.)
    pub(super) fn note_window_appeared_while_away(&mut self, wid: WindowId, space: SpaceId) {
        let on_screen: Vec<String> = self
            .space_state
            .screens
            .iter()
            .map(|screen| screen.display_uuid.clone())
            .collect();
        let listed = self.space_state.display_space_ids.values().flatten().any(|s| *s == space);
        if !listed {
            return;
        }
        self.note_window_placed_while_away(wid, space);
        let mut adopted = Vec::new();
        for (uuid, entry) in self.display_archive.entries.iter_mut() {
            if entry.homing.is_some()
                || entry.waiting_for.is_some()
                || on_screen.contains(uuid)
                || entry.desktops.contains(&space)
                || !entry.windows.iter().any(|window| window.wid == wid)
            {
                continue;
            }
            entry.windows.retain(|window| window.wid != wid);
            adopted.push(uuid.clone());
        }
        for uuid in adopted {
            info!(?wid, display = %uuid, space = space.get(), "Window moved by the user while its display is away; it stays where it was put");
            crate::sys::trace::act("archive_adopt", &(wid.idx.get(), space.get()));
        }
    }

    pub(super) fn homing_target(&self, uuid: &str, shown: SpaceId) -> SpaceId {
        let Some(entry) = self.display_archive.entries.get(uuid) else {
            return shown;
        };
        // A survivor whose desktop was destroyed gets a fresh one from macOS
        // on replug, listed first — not necessarily shown, since macOS can
        // bring the display back on one of its kept desktops. The destroyed
        // desktop's layout belongs on the fresh one; the kept ones have
        // their own.
        if entry.waiting_for.is_some() {
            let fresh = self
                .display_space_ids_now()
                .remove(uuid)
                .unwrap_or_default()
                .into_iter()
                .find(|space| !entry.desktops.contains(space));
            return fresh.unwrap_or(shown);
        }
        let still_there = self
            .space_state
            .display_space_ids
            .get(uuid)
            .is_some_and(|spaces| spaces.contains(&entry.space));
        if still_there { entry.space } else { shown }
    }

    fn home_display(&mut self, changes: &mut Changes, uuid: &str, new_space: SpaceId) {
        let Some(entry) = self.display_archive.entries.get(uuid) else {
            return;
        };
        let old_space = entry.space;
        let tracked: Vec<(WindowId, Option<WindowServerId>)> = entry
            .windows
            .iter()
            .filter(|window| self.state.windows.window(window.wid).is_some())
            .map(|window| (window.wid, window.wsid))
            .collect();

        // Even when the space survived and nothing left it, the layout is
        // put back from the snapshot: while the tree was squeezed onto the
        // other display, macOS re-laid its windows and the resize reports
        // were folded into the split ratios. The snapshot has the ratios
        // from before.

        // Carry the old space's workspaces over to the new id. This is also
        // what stops the old id's state leaking forever. Not when another
        // display is still showing the old space (the clamshell case above):
        // those workspaces are that display's now, and the snapshot is
        // restored into the new space's own workspaces instead.
        // "In use" means listed as a desktop of any display, shown or not:
        // remapping a desktop's workspaces away from under it leaves that
        // desktop with no tree the next time it is shown.
        let old_space_in_use = self
            .space_state
            .screens
            .iter()
            .any(|screen| screen.space == Some(old_space) && screen.display_uuid != uuid)
            || self
                .space_state
                .display_space_ids
                .iter()
                .any(|(display, spaces)| display != uuid && spaces.contains(&old_space));
        if !old_space_in_use {
            self.remap_desktop(old_space, new_space);
        }
        self.layout_manager.layout_engine.update_space_display(new_space, Some(uuid));

        // Every window with a window-server id is waited for, whether or not
        // the addition took the request: the window server is the only
        // authority on where a window is, and a window that arrives on the
        // new space by any route counts. Ones that never arrive are cut off by
        // the deadline.
        let mut waiting: HashMap<WindowId, SpaceId> = HashMap::default();
        let mut refused = 0usize;
        let addition = scripting_addition::is_available();
        for (wid, wsid) in &tracked {
            let target = &new_space;
            // Where the window server has the window, not where rift has it
            // assigned: the remap above just renamed the old space to the
            // new one in every assignment, so a window macOS merged into a
            // visitor's desktop but that rift had not yet caught up with
            // read as "already there" and was never moved.
            // macOS can have done the move itself — on replug it puts the
            // windows it merged out of the destroyed desktop onto the fresh
            // one — ahead of rift's assignment catching up. Such a window is
            // not sent again, but the restore still waits for it to be
            // assigned there, or it would find nothing to match.
            let assigned = self.assigned_space_for_window_id(*wid);
            let already_there = wsid.and_then(crate::sys::window_server::window_space).or(assigned)
                == Some(*target);
            if already_there {
                if assigned != Some(*target) {
                    waiting.insert(*wid, *target);
                }
                continue;
            }
            let Some(wsid) = wsid else {
                continue;
            };
            if !addition || !scripting_addition::move_window_to_space(wsid.as_u32(), target.get()) {
                refused += 1;
            } else {
                self.note_window_sent_to_space(*wsid);
            }
            waiting.insert(*wid, *target);
        }
        if refused > 0 {
            warn!(
                display = %uuid,
                refused,
                scripting_addition = addition,
                "Windows could not be sent back to the returned display; macOS 26 has no other way to move them (see sys::scripting_addition)"
            );
        }
        info!(
            display = %uuid,
            old_space = old_space.get(),
            new_space = new_space.get(),
            moving = waiting.len(),
            "Display returned; homing its windows"
        );

        let entry = self.display_archive.entries.get_mut(uuid).expect("checked above");
        entry.space = new_space;
        let immediate = waiting.is_empty();
        entry.homing = Some(Homing {
            space: new_space,
            from: old_space,
            waiting,
            started: crate::sys::trace::now(),
        });
        if immediate {
            self.finish_display_homing(changes, uuid);
            return;
        }
        self.schedule_homing_deadline(uuid.to_string());
    }

    pub(super) fn schedule_homing_deadline(&self, uuid: String) {
        let Some(sender) = self.communication_manager.events_tx.clone() else {
            return;
        };
        queue::main().after_f_s(
            Time::new_after(Time::NOW, HOMING_DEADLINE.as_nanos() as i64),
            (sender, uuid),
            |(sender, uuid)| sender.send(Event::DisplayHomingDeadline(uuid)),
        );
    }

    /// Runs after every event while a return trip is in flight: once every
    /// window asked to move home is reported on the new space, restore.
    pub(super) fn advance_display_homing(&mut self, changes: &mut Changes) {
        self.advance_record(changes);
        if !self.display_archive.any_homing() {
            return;
        }
        let uuids: Vec<String> = self.display_archive.entries.keys().cloned().collect();
        for uuid in uuids {
            let Some(waiting) = self
                .display_archive
                .entries
                .get(&uuid)
                .and_then(|entry| entry.homing.as_ref())
                .map(|homing| homing.waiting.clone())
            else {
                continue;
            };
            let landed: HashSet<WindowId> = waiting
                .iter()
                .filter(|(wid, target)| {
                    self.state.windows.window(**wid).is_none()
                        || self.assigned_space_for_window_id(**wid) == Some(**target)
                })
                .map(|(wid, _)| *wid)
                .collect();
            let Some(homing) = self
                .display_archive
                .entries
                .get_mut(&uuid)
                .and_then(|entry| entry.homing.as_mut())
            else {
                continue;
            };
            homing.waiting.retain(|wid, _| !landed.contains(wid));
            if homing.waiting.is_empty() {
                self.finish_display_homing(changes, &uuid);
            }
        }
    }

    /// The deadline fired: restore with whatever has landed.
    pub(super) fn handle_display_homing_deadline(&mut self, changes: &mut Changes, uuid: &str) {
        if uuid == super::display_record::RECORD_DEADLINE_KEY {
            self.handle_record_deadline(changes);
            return;
        }
        let Some(entry) = self.display_archive.entries.get(uuid) else {
            return;
        };
        let Some(homing) = entry.homing.as_ref() else {
            return;
        };
        if !homing.waiting.is_empty() {
            warn!(
                display = %uuid,
                still_away = homing.waiting.len(),
                waited_ms = homing.started.elapsed().as_millis(),
                "Not every window made it home before the deadline; restoring without them"
            );
        }
        self.finish_display_homing(changes, uuid);
    }

    fn finish_display_homing(&mut self, changes: &mut Changes, uuid: &str) {
        let Some(mut entry) = self.display_archive.entries.remove(uuid) else {
            return;
        };
        let Some(homing) = entry.homing.take() else {
            return;
        };
        let space = homing.space;

        // Windows that made it home get their own float/tile choice back; the
        // snapshot decides how they are projected. Ones still away keep the
        // float override, or the app rules would tile them into a tree on a
        // display they do not belong to.
        for window in &entry.windows {
            if homing.waiting.contains_key(&window.wid) {
                continue;
            }
            if self.state.windows.window(window.wid).is_some() {
                self.state.windows.restore_user_floating(window.wid, window.user_floating);
            }
        }

        let request = RestoreRequest {
            scope: RestoreScope::Space,
            active_space: space,
            source: RestoreSource::CurrentSpace,
        };
        let layout_settings = self.config.settings.layout.clone();
        match self.layout_manager.layout_engine.restore_layout_from_snapshot(
            &entry.snapshot,
            request,
            homing.from,
            &mut self.state.windows,
            &layout_settings,
        ) {
            Ok(report) => {
                info!(
                    display = %uuid,
                    space = space.get(),
                    matched = report.matched,
                    unmatched = report.unmatched,
                    "Restored the display's layout"
                );
                // The restored state is the user's intent for these windows,
                // so it outranks the app rules from here on: a window the
                // snapshot tiles has no other defence against a catch-all
                // floating rule when it next appears on a space.
                for window in &entry.windows {
                    if homing.waiting.contains_key(&window.wid)
                        || self.state.windows.window(window.wid).is_none()
                        || self.assigned_space_for_window_id(window.wid) != Some(space)
                    {
                        continue;
                    }
                    let floating = self.layout_manager.layout_engine.is_window_floating(window.wid);
                    self.state.windows.set_user_floating(window.wid, floating);
                }
            }
            Err(error) => {
                warn!(display = %uuid, space = space.get(), %error, "Could not restore the display's layout");
                return;
            }
        }
        self.expose_space_if_known(space);
        changes.membership_for(Some(space));
        changes.inventory_all = true;
        changes.arrange(Some(space), Presentation::Force);
    }
}

/// Each display's desktops in the window server's own order, where the
/// snapshot carries one (`ForwardedSpaceState::display_space_order`), else as
/// `display_space_ids` sorts them. A display whose ordered list does not hold
/// exactly the desktops the snapshot lists keeps the sorted one: a snapshot
/// put together by hand, as a test or an old trace does, says nothing about
/// order.
pub(super) fn desktops_in_order(
    ids: &HashMap<String, Vec<SpaceId>>,
    order: &HashMap<String, Vec<SpaceId>>,
) -> HashMap<String, Vec<SpaceId>> {
    ids.iter()
        .map(|(display, listed)| {
            let ordered = order.get(display).filter(|ordered| {
                ordered.len() == listed.len() && ordered.iter().all(|space| listed.contains(space))
            });
            (display.clone(), ordered.unwrap_or(listed).clone())
        })
        .collect()
}

/// Where the record meets upstream's snapshot flow: the hooks
/// `handle_authoritative_space_snapshot` calls, in its order
/// (docs/upstream-sync-plan.md, (b) step 5).
impl Reactor {
    /// A snapshot that changes the display set, before anything there reads
    /// the new displays. An arrival with no record standing records the
    /// display that was already here (DC-32 to DC-34); a departure records
    /// everything and settles the survivor (DC-05 to DC-38); the float and
    /// tile modes archive what departed (DC-02, DC-03).
    ///
    /// Upstream's quarantine held the window model still while the displays
    /// changed, so it is the arrangement from before the churn, and both
    /// records fall back on it when no window left a tree first.
    pub(super) fn record_display_set_change(
        &mut self,
        changes: &mut Changes,
        screens: &[ScreenInfo],
        display_space_ids: &HashMap<String, Vec<SpaceId>>,
    ) {
        if !self.display_archive_enabled() {
            return;
        }
        let active_displays: Vec<String> =
            screens.iter().map(|screen| screen.display_uuid.clone()).collect();
        // An arrival is recorded against the display set from before it, and
        // from the pre-churn snapshot -- which the departure handling below
        // consumes on every change of display set, whether or not anything
        // departed. So first. It only acts when nothing departed, so it never
        // competes with a departure's record.
        if self.config.settings.displaced_windows == DisplacedWindows::Spaces {
            self.record_arrival(&active_displays);
        }
        let departed = self.departed_displays(&active_displays);
        self.archive_departed_displays(
            changes,
            departed,
            &active_displays,
            screens,
            display_space_ids,
        );
    }

    /// The displays the last accepted snapshot had and this one has not,
    /// with the desktop each was showing. Upstream keeps a last desktop for
    /// every display it has ever seen and never forgets one, so the engine
    /// cannot answer this the way the fork's did.
    fn departed_displays(&self, active_displays: &[String]) -> Vec<(String, SpaceId)> {
        let mut departed: Vec<(String, SpaceId)> = self
            .space_state
            .screens
            .iter()
            .filter(|screen| !active_displays.contains(&screen.display_uuid))
            .filter_map(|screen| {
                let shown = screen.space.or_else(|| {
                    self.layout_manager
                        .layout_engine
                        .last_space_for_display_uuid(&screen.display_uuid)
                })?;
                Some((screen.display_uuid.clone(), shown))
            })
            .collect();
        departed.sort();
        departed
    }

    /// After a snapshot's windows have been reconciled: the tile mode's
    /// cluster (DC-03), and the appearances the spaces actor dropped.
    ///
    /// Upstream drops every `WindowServerAppeared` while the topology is not
    /// authoritative, which is from any display change or desktop switch
    /// until its snapshot is accepted. Three of the record's rules are fed by
    /// them: aftercare (DC-29), sending a window back off a display the record
    /// does not know (DC-39), and a placement while a display is away
    /// (DC-20, DC-53). A snapshot ending such a stretch has what those notices
    /// would have said for the desktops on screen -- each window it lists on a
    /// desktop it was not listed on before, where that desktop was on screen
    /// before too -- and that is replayed to them. A window that only came into
    /// view with its desktop has not moved, and is left out.
    pub(super) fn after_display_snapshot(
        &mut self,
        previous_screens: &[ScreenInfo],
        window_spaces_before: &HashMap<WindowServerId, SpaceId>,
        appearances_dropped: bool,
    ) {
        if !self.display_archive_enabled() {
            return;
        }
        self.settle_displaced_windows();
        if !appearances_dropped {
            return;
        }
        let shown_before: HashSet<SpaceId> =
            previous_screens.iter().filter_map(|screen| screen.space).collect();
        let mut arrived: Vec<(WindowId, SpaceId)> = self
            .space_state
            .active_window_spaces
            .iter()
            .filter(|(wsid, space)| {
                window_spaces_before.get(wsid) != Some(space)
                    && (window_spaces_before.contains_key(wsid) || shown_before.contains(space))
            })
            .filter_map(|(wsid, space)| {
                Some((self.state.windows.tracked_window_id(*wsid)?, *space))
            })
            .collect();
        arrived.sort();
        for (wid, space) in arrived {
            self.note_window_appeared_for_record(wid, space);
        }
    }

    /// Whether one of upstream's remaps -- a desktop gone from a display and
    /// one new on it, taken for its replacement -- is the display record's to
    /// make instead. A desktop a standing record holds is paired with its
    /// replacement by the windows on it (DC-16); carried over here first, its
    /// tree would go to whichever new desktop happened to be listed, and the
    /// record's own pairing would find nothing left to carry. A desktop rift
    /// made at a departure, or one the return found it had no use for and is
    /// retiring, replaces nothing.
    pub(super) fn remap_belongs_to_record(&self, previous: SpaceId, space: SpaceId) -> bool {
        if !self.display_archive_enabled() {
            return false;
        }
        let record = self.display_archive.record.as_ref();
        let ours = record
            .is_some_and(|record| record.holds_desktop(previous) || record.made_desktop(space))
            || self.display_archive.retiring.iter().any(|(s, _)| *s == space);
        if ours {
            crate::sys::trace::act("remap_skipped_record", &(previous.get(), space.get()));
        }
        ours
    }

    /// A layout command, before it runs. A record standing has to know the
    /// user edited these desktops, because after the fact their edit and the
    /// window server's look the same -- the same windows in another order
    /// (DC-25). And a displaced window the command is about is the user's now,
    /// on the display it is on (DC-53).
    pub(super) fn note_layout_command_for_record(
        &mut self,
        command: &crate::layout_engine::LayoutCommand,
    ) {
        if !self.display_archive_enabled() || self.display_archive.is_empty() {
            return;
        }
        let commanded: Vec<SpaceId> = self
            .command_context_space()
            .into_iter()
            .chain(self.space_state.screens.iter().filter_map(|screen| screen.space))
            .collect();
        self.note_user_layout_command(&commanded);
        let mut windows: Vec<WindowId> = Vec::new();
        if super::admission::targets_focused_window(command)
            && let Some(wid) = self.main_window()
        {
            windows.push(wid);
        }
        if let crate::layout_engine::LayoutCommand::SwapWindows(a, b) = command {
            windows.push(WindowId::new(a.pid, a.idx));
            windows.push(WindowId::new(b.pid, b.idx));
        }
        for wid in windows {
            self.adopt_displaced_window(wid);
        }
    }

    /// A window the window server reports on a user desktop it was not on:
    /// what aftercare, a record standing and an absent display's archive each
    /// make of it.
    pub(super) fn note_window_appeared_for_record(&mut self, wid: WindowId, space: SpaceId) {
        if !self.display_archive_enabled() {
            return;
        }
        self.correct_straggler_after_return(wid, space);
        self.keep_record_window_off_an_unknown_display(wid, space);
        self.note_window_appeared_while_away(wid, space);
    }
}

/// What `layout.ron` keeps of the archive (`model::display_archive`).
impl DisplayArchive {
    pub(super) fn saved(&self) -> SavedDisplayArchive {
        let mut given_up: Vec<SavedRecordedDisplay> = self
            .given_up
            .values()
            .map(super::display_record::RecordedDisplay::saved)
            .collect();
        given_up.sort_by(|a, b| a.uuid.cmp(&b.uuid));
        let mut entries: Vec<(String, SavedArchivedDisplay)> =
            self.entries.iter().map(|(uuid, entry)| (uuid.clone(), entry.saved())).collect();
        entries.sort_by(|a, b| a.0.cmp(&b.0));
        SavedDisplayArchive {
            record: self.record.as_ref().map(super::display_record::DisplayRecord::saved),
            given_up,
            last_departure: self
                .last_departure
                .as_ref()
                .map(super::display_record::DepartureSnapshot::saved),
            entries,
        }
    }

    /// Takes up the archive a restart found in the file.
    pub(super) fn restore_saved(&mut self, saved: SavedDisplayArchive) {
        self.record = saved.record.map(super::display_record::DisplayRecord::from_saved);
        self.given_up = saved
            .given_up
            .into_iter()
            .map(|d| {
                (
                    d.uuid.clone(),
                    super::display_record::RecordedDisplay::from_saved(d),
                )
            })
            .collect();
        self.last_departure =
            saved.last_departure.map(super::display_record::DepartureSnapshot::from_saved);
        self.entries = saved
            .entries
            .into_iter()
            .filter_map(|(uuid, entry)| Some((uuid, ArchivedDisplay::from_saved(entry)?)))
            .collect();
    }
}

impl ArchivedDisplay {
    fn saved(&self) -> SavedArchivedDisplay {
        SavedArchivedDisplay {
            space: Some(self.space),
            snapshot: self.snapshot.clone(),
            windows: self
                .windows
                .iter()
                .map(|window| SavedExiledWindow {
                    wid: window.wid,
                    wsid: window.wsid,
                    user_floating: window.user_floating,
                    was_tiled: window.was_tiled,
                })
                .collect(),
            settled: self.settled,
            parked_on: self.parked_on,
            waiting_for: self.waiting_for.clone(),
            desktops: self.desktops.clone(),
        }
    }

    /// A return trip in flight is not kept: the display's return starts it
    /// again.
    fn from_saved(saved: SavedArchivedDisplay) -> Option<Self> {
        Some(ArchivedDisplay {
            space: saved.space?,
            snapshot: saved.snapshot,
            windows: saved
                .windows
                .into_iter()
                .map(|window| ExiledWindow {
                    wid: window.wid,
                    wsid: window.wsid,
                    user_floating: window.user_floating,
                    was_tiled: window.was_tiled,
                })
                .collect(),
            settled: saved.settled,
            parked_on: saved.parked_on,
            waiting_for: saved.waiting_for,
            desktops: saved.desktops,
            homing: None,
        })
    }
}

impl Reactor {
    /// Before a save: what the file is to keep of the archive. Off with the
    /// record, it keeps nothing.
    pub(super) fn prepare_layout_save(&mut self) {
        let archive = self.display_archive_enabled().then(|| self.display_archive.saved());
        self.layout_manager.layout_engine.set_display_archive(archive);
    }

    /// At start: the archive the restored file carried, if it carried one,
    /// taken up as the record and archives it was when rift stopped. A
    /// display that went while rift was down -- or came back -- is then the
    /// record's to handle like any other.
    pub(super) fn take_up_saved_display_archive(&mut self) {
        let Some(saved) = self.layout_manager.layout_engine.take_display_archive() else {
            return;
        };
        if !self.display_archive_enabled() {
            return;
        }
        let record = saved.record.as_ref().map(|record| record.displays.len());
        info!(
            record_displays = ?record,
            given_up = saved.given_up.len(),
            archived = saved.entries.len(),
            "Took up the display archive saved before rift restarted"
        );
        crate::sys::trace::act("archive_restored", &(record, saved.given_up.len()));
        self.display_archive.restore_saved(saved);
    }
}
