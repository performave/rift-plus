//! An app that relaunches itself gets its windows back on their desktops.
//!
//! An update or a crash restarts an app as a new process, and its windows
//! come back as new windows: new ids, nothing tying them to the ones that
//! went. macOS opens each on whatever desktop its display is showing at that
//! moment, so the window that lived on the third desktop comes back on the
//! first, and the third is left empty. Claude updates itself that way while
//! the screen is locked, hours before anyone looks, and to the user it reads
//! as the desktops failing to come back from sleep.
//!
//! So rift remembers, for a short while after an app's process goes away,
//! which desktop each of its windows was on. When the same app (by bundle
//! id) launches again within that while, a window of the new process with the
//! title of one of the old ones is sent to that window's desktop before it is
//! tiled, and keeps the floating choice the user had made for it.
//!
//! Only a relaunch: an app quit and started again later opens where the user
//! is, as it always has. And only the windows the new process brings back
//! soon after it starts: one the user opens later is where they opened it.
//! Time with the screen locked or the Mac asleep counts toward neither while.
//! Nobody quit or opened anything then, and an app relaunched behind the lock
//! screen shows its windows only once the screen is unlocked.

use std::time::{Duration, Instant};

use objc2_core_foundation::{CGRect, CGSize};
use tracing::{info, warn};

use super::Reactor;
use crate::actor::app::{WindowId, pid_t};
use crate::sys::app::AppInfo;
use crate::sys::geometry::CGRectExt;
use crate::sys::screen::SpaceId;
use crate::sys::{scripting_addition, window_server};

/// How long before an app's process goes away a window it closed still
/// counts as one of the windows it had. An app quitting normally closes its
/// windows first, a few milliseconds before the process ends.
const CLOSED_ON_THE_WAY_OUT: Duration = Duration::from_secs(10);

/// How long after an app's process goes away a launch of the same app is its
/// relaunch. An update relaunches in a second or two, an installer in a few
/// more; a person quitting and starting it again by hand is no slower.
const RELAUNCH_GAP: Duration = Duration::from_secs(60);

/// How long after the relaunch its windows are taken for the old ones. The
/// app restores them as it starts; a window opened after that is the user's.
const RESTORE_WINDOW: Duration = Duration::from_secs(60);

/// How many away periods to keep. Each departure lives a minute or two of
/// present time, so only the latest few can overlap one.
const AWAY_LOG_LEN: usize = 16;

#[derive(Default)]
pub(super) struct Relaunch {
    /// Windows taken out of rift's model in the last moments, in case their
    /// app is on its way out.
    closed: Vec<(WindowId, Instant, Remembered)>,
    departures: Vec<Departure>,
    away: AwayLog,
}

/// Where one window of a departed app was.
#[derive(Debug, Clone, PartialEq)]
pub(super) struct Remembered {
    pub(super) title: String,
    pub(super) size: CGSize,
    pub(super) space: SpaceId,
    pub(super) user_floating: Option<bool>,
}

#[derive(Debug)]
struct Departure {
    bundle_id: String,
    pid: pid_t,
    at: Instant,
    /// The new process and when it launched, once one has.
    relaunched: Option<(pid_t, Instant)>,
    windows: Vec<Remembered>,
}

impl Relaunch {
    /// A window is leaving rift's model. Kept for `CLOSED_ON_THE_WAY_OUT`, in
    /// case its app is quitting.
    pub(super) fn note_closed(&mut self, window: WindowId, remembered: Remembered, now: Instant) {
        self.prune(now);
        self.closed.retain(|(wid, ..)| *wid != window);
        self.closed.push((window, now, remembered));
    }

    /// `pid`'s process has gone away. `live` are the windows rift still had
    /// for it; the ones it closed on the way out are added to them.
    pub(super) fn note_exit(
        &mut self,
        pid: pid_t,
        bundle_id: &str,
        live: Vec<(WindowId, Remembered)>,
        now: Instant,
    ) -> usize {
        self.prune(now);
        let mut windows: Vec<Remembered> = Vec::new();
        let mut seen: Vec<WindowId> = Vec::new();
        for (wid, remembered) in live {
            seen.push(wid);
            windows.push(remembered);
        }
        let (closed, kept): (Vec<_>, Vec<_>) = std::mem::take(&mut self.closed)
            .into_iter()
            .partition(|(wid, ..)| wid.pid == pid);
        self.closed = kept;
        windows.extend(
            closed
                .into_iter()
                .filter(|(wid, ..)| !seen.contains(wid))
                .map(|(_, _, remembered)| remembered),
        );
        // A newer exit of the same app supersedes an older one: its windows
        // are where the app last had them.
        self.departures.retain(|departure| departure.bundle_id != bundle_id);
        if windows.is_empty() {
            return 0;
        }
        let count = windows.len();
        self.departures.push(Departure {
            bundle_id: bundle_id.to_owned(),
            pid,
            at: now,
            relaunched: None,
            windows,
        });
        count
    }

    /// `pid` has launched. If it is the relaunch of an app that went away a
    /// moment ago, claims that app's windows for it and says how many.
    pub(super) fn note_launch(&mut self, pid: pid_t, bundle_id: &str, now: Instant) -> usize {
        self.prune(now);
        let Some(departure) = self.departures.iter_mut().find(|departure| {
            departure.bundle_id == bundle_id
                && departure.pid != pid
                && departure.relaunched.is_none()
        }) else {
            return 0;
        };
        departure.relaunched = Some((pid, now));
        departure.windows.len()
    }

    /// The old window a window of a relaunched process is coming back as, if
    /// it is one: the same title, and among several with that title the
    /// uniquely nearest in size. Taken, so it is handed out once.
    pub(super) fn take_home(
        &mut self,
        pid: pid_t,
        title: &str,
        size: CGSize,
        now: Instant,
    ) -> Option<Remembered> {
        self.prune(now);
        if title.trim().is_empty() {
            return None;
        }
        let index = self
            .departures
            .iter()
            .position(|departure| departure.relaunched.is_some_and(|(new, _)| new == pid))?;
        let departure = &mut self.departures[index];
        let distance = |remembered: &Remembered| {
            (remembered.size.width - size.width).abs()
                + (remembered.size.height - size.height).abs()
        };
        let mut best: Option<(usize, f64)> = None;
        let mut tied = false;
        for (i, remembered) in departure.windows.iter().enumerate() {
            if remembered.title != title {
                continue;
            }
            let d = distance(remembered);
            match best {
                Some((_, nearest)) if d > nearest => {}
                Some((_, nearest)) if d == nearest => tied = true,
                _ => {
                    best = Some((i, d));
                    tied = false;
                }
            }
        }
        let (i, _) = best.filter(|_| !tied)?;
        let remembered = departure.windows.remove(i);
        if departure.windows.is_empty() {
            self.departures.remove(index);
        }
        Some(remembered)
    }

    pub(super) fn note_away(&mut self, away: Away, is_away: bool, now: Instant) {
        self.away.set(away, is_away, now);
    }

    fn prune(&mut self, now: Instant) {
        let away = &self.away;
        self.closed
            .retain(|(_, at, _)| away.present_since(*at, now) <= CLOSED_ON_THE_WAY_OUT);
        self.departures.retain(|departure| match departure.relaunched {
            None => away.present_since(departure.at, now) <= RELAUNCH_GAP,
            Some((_, at)) => away.present_since(at, now) <= RESTORE_WINDOW,
        });
    }
}

/// Why nobody is at the Mac.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Away {
    Asleep,
    Locked,
}

/// When the Mac was asleep or its screen locked, to take out of the time
/// that has passed.
#[derive(Default)]
struct AwayLog {
    asleep: bool,
    locked: bool,
    /// Away periods, oldest first; the last is open while still away.
    periods: Vec<(Instant, Option<Instant>)>,
}

impl AwayLog {
    fn is_away(&self) -> bool { self.asleep || self.locked }

    fn set(&mut self, away: Away, is_away: bool, now: Instant) {
        let was_away = self.is_away();
        match away {
            Away::Asleep => self.asleep = is_away,
            Away::Locked => self.locked = is_away,
        }
        match (was_away, self.is_away()) {
            (false, true) => {
                self.periods.push((now, None));
                if self.periods.len() > AWAY_LOG_LEN {
                    self.periods.remove(0);
                }
            }
            (true, false) => {
                if let Some((_, end @ None)) = self.periods.last_mut() {
                    *end = Some(now);
                }
            }
            _ => {}
        }
    }

    /// The time since `since` that somebody was at the Mac.
    fn present_since(&self, since: Instant, now: Instant) -> Duration {
        let away: Duration = self
            .periods
            .iter()
            .map(|&(start, end)| {
                let start = start.max(since);
                let end = end.unwrap_or(now).min(now);
                end.saturating_duration_since(start)
            })
            .sum();
        now.saturating_duration_since(since).saturating_sub(away)
    }
}

impl Reactor {
    /// What to remember of `wid` for its app's relaunch: a window rift
    /// manages, with a title to know it by, on a desktop.
    fn remembered_for_relaunch(&self, wid: WindowId) -> Option<Remembered> {
        let window = self.state.windows.window(wid)?;
        if !self.state.windows.is_admitted(wid) || window.info.title.trim().is_empty() {
            return None;
        }
        let space = self.assigned_space_for_window_id(wid)?;
        Some(Remembered {
            title: window.info.title.clone(),
            size: window.frame_monotonic.size,
            space,
            user_floating: self.state.windows.user_floating(wid),
        })
    }

    /// `wid` is about to leave rift's model. If its app is quitting, this is
    /// the last chance to see where it was.
    pub(super) fn remember_window_for_relaunch(&mut self, wid: WindowId) {
        if let Some(remembered) = self.remembered_for_relaunch(wid) {
            self.relaunch.note_closed(wid, remembered, crate::sys::trace::now());
        }
    }

    /// `pid`'s process has gone away: remember where its windows were, for a
    /// relaunch. Before its windows leave the model.
    pub(super) fn remember_app_for_relaunch(&mut self, pid: pid_t) {
        let Some(bundle_id) =
            self.app_manager.apps.get(&pid).and_then(|app| app.info.bundle_id.clone())
        else {
            return;
        };
        let live: Vec<(WindowId, Remembered)> = self
            .state
            .windows
            .window_ids_for_pid(pid)
            .filter_map(|wid| self.remembered_for_relaunch(wid).map(|r| (wid, r)))
            .collect();
        let count = self.relaunch.note_exit(pid, &bundle_id, live, crate::sys::trace::now());
        if count > 0 {
            info!(
                pid,
                bundle_id,
                count,
                "An app went away; remembering its windows' desktops for a relaunch"
            );
        }
    }

    /// `pid` has launched: if it is an app relaunching, its windows are to go
    /// back where the old process had them.
    pub(super) fn note_launch_for_relaunch(&mut self, pid: pid_t, info: &AppInfo) {
        let Some(bundle_id) = info.bundle_id.as_deref() else {
            return;
        };
        let count = self.relaunch.note_launch(pid, bundle_id, crate::sys::trace::now());
        if count > 0 {
            info!(
                pid,
                bundle_id, count, "An app relaunched; its windows go back to their desktops"
            );
        }
    }

    pub(super) fn note_away_for_relaunch(&mut self, away: Away, is_away: bool) {
        self.relaunch.note_away(away, is_away, crate::sys::trace::now());
    }

    /// A window rift has just learnt of. If it is a relaunched app bringing
    /// back one of its old windows, and macOS opened it on another desktop,
    /// send it to the old window's desktop -- before it is tiled where it
    /// landed. Returns the desktop it was sent to, which the caller must take
    /// over any reading of where the window is that it made before the move.
    pub(super) fn send_relaunched_window_home(&mut self, wid: WindowId) -> Option<SpaceId> {
        let window = self.state.windows.window(wid)?;
        let (title, frame, wsid) = (
            window.info.title.clone(),
            window.frame_monotonic,
            window.info.sys_id,
        );
        let home =
            self.relaunch.take_home(wid.pid, &title, frame.size, crate::sys::trace::now())?;
        if let Some(floating) = home.user_floating
            && self.state.windows.user_floating(wid).is_none()
        {
            self.state.windows.set_user_floating(wid, floating);
        }
        let wsid = wsid?;
        let landed = window_server::window_space(wsid);
        if landed == Some(home.space) {
            info!(
                ?wid,
                space = home.space.get(),
                "A relaunched app's window came back on its own desktop"
            );
            return None;
        }
        // Only to a desktop still there, an ordinary one, on the display the
        // window came back on. A move to another display's desktop leaves the
        // frame on this one, and nothing would carry a float across.
        let home_display = self
            .space_state
            .display_space_ids
            .iter()
            .find(|(_, spaces)| spaces.contains(&home.space))
            .map(|(uuid, _)| uuid.clone());
        let Some(home_display) = home_display else {
            info!(
                ?wid,
                home = home.space.get(),
                "A relaunched app's window had a desktop that is gone; left where macOS put it"
            );
            return None;
        };
        if !window_server::space_is_user(home.space.get()) {
            info!(
                ?wid,
                home = home.space.get(),
                "A relaunched app's window was on a fullscreen desktop; left where macOS put it"
            );
            return None;
        }
        if self.display_of_frame(frame).as_deref() != Some(home_display.as_str()) {
            info!(
                ?wid,
                home = home.space.get(),
                "A relaunched app's window came back on another display; left where macOS put it"
            );
            return None;
        }
        if !scripting_addition::is_available() {
            warn!(
                ?wid,
                landed = landed.map(|space| space.get()),
                home = home.space.get(),
                "A relaunched app's window came back on the wrong desktop; sending it home needs the scripting addition"
            );
            return None;
        }
        if scripting_addition::move_window_to_space(wsid.as_u32(), home.space.get()) {
            self.note_window_sent_to_space(wsid);
            info!(
                ?wid,
                landed = landed.map(|space| space.get()),
                home = home.space.get(),
                "A relaunched app's window came back on the wrong desktop; sent it home"
            );
            crate::sys::trace::act(
                "relaunch_home",
                &(wid.idx.get(), landed.map(|space| space.get()), home.space.get()),
            );
            Some(home.space)
        } else {
            warn!(
                ?wid,
                home = home.space.get(),
                "Could not send a relaunched app's window home"
            );
            None
        }
    }

    /// The display most of `frame` is on.
    fn display_of_frame(&self, frame: CGRect) -> Option<String> {
        self.space_state
            .screens
            .iter()
            .filter_map(|screen| {
                let overlap = screen.frame.intersection(&frame);
                (overlap.size.width > 1.0 && overlap.size.height > 1.0)
                    .then(|| (&screen.display_uuid, overlap.size.width * overlap.size.height))
            })
            .max_by(|a, b| a.1.total_cmp(&b.1))
            .map(|(uuid, _)| uuid.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn remembered(title: &str, width: f64, space: u64) -> Remembered {
        Remembered {
            title: title.to_owned(),
            size: CGSize::new(width, 800.),
            space: SpaceId::new(space),
            user_floating: None,
        }
    }

    fn secs(s: u64) -> Duration { Duration::from_secs(s) }

    #[test]
    fn a_relaunch_takes_back_the_old_windows_by_title() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        let old = |idx| WindowId::new(10, idx);
        relaunch.note_exit(
            10,
            "com.example",
            vec![
                (old(1), remembered("Main", 1000., 167)),
                (old(2), remembered("Chat", 900., 278)),
            ],
            t0,
        );
        assert_eq!(relaunch.note_launch(20, "com.example", t0 + secs(2)), 2);
        assert_eq!(
            relaunch.take_home(20, "Main", CGSize::new(2550., 1399.), t0 + secs(3)),
            Some(remembered("Main", 1000., 167))
        );
        assert_eq!(
            relaunch.take_home(20, "Main", CGSize::new(2550., 1399.), t0 + secs(3)),
            None,
            "each old window is handed out once"
        );
        assert_eq!(
            relaunch.take_home(20, "Other", CGSize::new(900., 800.), t0 + secs(3)),
            None
        );
        assert_eq!(
            relaunch.take_home(20, "Chat", CGSize::new(900., 800.), t0 + secs(4)),
            Some(remembered("Chat", 900., 278))
        );
    }

    #[test]
    fn another_app_or_the_same_process_is_not_a_relaunch() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_exit(
            10,
            "com.example",
            vec![(WindowId::new(10, 1), remembered("Main", 1000., 5))],
            t0,
        );
        assert_eq!(relaunch.note_launch(10, "com.example", t0 + secs(1)), 0);
        assert_eq!(relaunch.note_launch(20, "com.other", t0 + secs(1)), 0);
        assert_eq!(
            relaunch.take_home(20, "Main", CGSize::new(1000., 800.), t0 + secs(2)),
            None
        );
    }

    #[test]
    fn a_launch_long_after_the_exit_is_not_a_relaunch() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_exit(
            10,
            "com.example",
            vec![(WindowId::new(10, 1), remembered("Main", 1000., 5))],
            t0,
        );
        assert_eq!(
            relaunch.note_launch(20, "com.example", t0 + RELAUNCH_GAP + secs(1)),
            0
        );
    }

    #[test]
    fn a_window_opened_long_after_the_relaunch_stays_where_it_opened() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_exit(
            10,
            "com.example",
            vec![(WindowId::new(10, 1), remembered("Main", 1000., 5))],
            t0,
        );
        relaunch.note_launch(20, "com.example", t0 + secs(1));
        assert_eq!(
            relaunch.take_home(
                20,
                "Main",
                CGSize::new(1000., 800.),
                t0 + secs(1) + RESTORE_WINDOW + secs(1)
            ),
            None
        );
    }

    /// The incident: Claude relaunched to update with the screen locked, and
    /// its window turned up at the unlock, four and a half hours later.
    #[test]
    fn time_behind_the_lock_screen_does_not_count() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_away(Away::Locked, true, t0);
        relaunch.note_exit(
            10,
            "com.example",
            vec![(WindowId::new(10, 1), remembered("Claude", 2550., 167))],
            t0 + secs(300),
        );
        assert_eq!(relaunch.note_launch(20, "com.example", t0 + secs(302)), 1);
        let unlocked = t0 + secs(4 * 3600 + 1800);
        relaunch.note_away(Away::Locked, false, unlocked);
        assert_eq!(
            relaunch.take_home(20, "Claude", CGSize::new(2550., 1399.), unlocked + secs(8)),
            Some(remembered("Claude", 2550., 167))
        );
    }

    #[test]
    fn present_time_before_going_away_still_counts() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_exit(
            10,
            "com.example",
            vec![(WindowId::new(10, 1), remembered("Main", 1000., 5))],
            t0,
        );
        // Quit by hand, then away: the minute was mostly spent before.
        relaunch.note_away(Away::Asleep, true, t0 + secs(50));
        relaunch.note_away(Away::Asleep, false, t0 + secs(3600));
        assert_eq!(relaunch.note_launch(20, "com.example", t0 + secs(3600 + 20)), 0);
    }

    #[test]
    fn windows_closed_on_the_way_out_are_remembered_with_the_rest() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_closed(WindowId::new(10, 1), remembered("Closed first", 1000., 5), t0);
        relaunch.note_closed(WindowId::new(11, 1), remembered("Another app's", 1000., 5), t0);
        relaunch.note_closed(WindowId::new(10, 2), remembered("Long ago", 1000., 5), t0);
        let exit = t0 + secs(2);
        assert_eq!(
            relaunch.note_exit(
                10,
                "com.example",
                vec![(WindowId::new(10, 3), remembered("Live", 1000., 7))],
                exit
            ),
            3
        );
        relaunch.note_launch(20, "com.example", exit + secs(1));
        assert!(
            relaunch
                .take_home(20, "Closed first", CGSize::new(1000., 800.), exit + secs(2))
                .is_some()
        );
        assert!(
            relaunch
                .take_home(20, "Live", CGSize::new(1000., 800.), exit + secs(2))
                .is_some()
        );
        assert!(
            relaunch
                .take_home(20, "Another app's", CGSize::new(1000., 800.), exit + secs(2))
                .is_none()
        );
    }

    #[test]
    fn a_window_closed_well_before_the_exit_is_forgotten() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_closed(WindowId::new(10, 1), remembered("Closed", 1000., 5), t0);
        let exit = t0 + CLOSED_ON_THE_WAY_OUT + secs(1);
        assert_eq!(relaunch.note_exit(10, "com.example", Vec::new(), exit), 0);
    }

    #[test]
    fn equal_titles_go_to_the_nearest_size_and_a_tie_to_neither() {
        let t0 = Instant::now();
        let mut relaunch = Relaunch::default();
        relaunch.note_exit(
            10,
            "com.example",
            vec![
                (WindowId::new(10, 1), remembered("Untitled", 600., 5)),
                (WindowId::new(10, 2), remembered("Untitled", 1200., 7)),
            ],
            t0,
        );
        relaunch.note_launch(20, "com.example", t0 + secs(1));
        assert_eq!(
            relaunch.take_home(20, "Untitled", CGSize::new(900., 800.), t0 + secs(2)),
            None
        );
        assert_eq!(
            relaunch
                .take_home(20, "Untitled", CGSize::new(1150., 800.), t0 + secs(2))
                .map(|r| r.space),
            Some(SpaceId::new(7))
        );
    }
}

#[cfg(test)]
mod reactor_tests {
    use objc2_core_foundation::CGPoint;
    use test_log::test;

    use super::super::testing::*;
    use super::super::{Event, Reactor};
    use super::*;
    use crate::actor::app::AppThreadHandle;
    use crate::actor::spaces::ForwardedSpaceState;
    use crate::layout_engine::LayoutEvent;
    use crate::sys::scripting_addition::test_hooks as sa;
    use crate::sys::window_server::{WindowServerId, set_window_spaces_override};

    const BUNDLE: &str = "com.example.relaunching";

    fn screen() -> CGRect { CGRect::new(CGPoint::new(0., 0.), CGSize::new(1440., 900.)) }
    fn shown() -> SpaceId { SpaceId::new(1) }
    fn home() -> SpaceId { SpaceId::new(2) }

    fn owns_both(state: &mut ForwardedSpaceState) {
        state
            .display_space_ids
            .insert("test-display-0".to_string(), vec![shown(), home()]);
    }

    /// An app with one window, "Main", tiled on `home`, while the display
    /// shows `shown`.
    fn reactor_with_window_on_home() -> Reactor {
        sa::set_available(true);
        let mut reactor = test_reactor();
        reactor.add_test_app_with_info(10, BUNDLE, "Relaunching");
        reactor.handle_event(space_state_event_with(
            vec![screen()],
            vec![Some(home())],
            owns_both,
        ));
        let wid = WindowId::new(10, 1);
        let wsid = WindowServerId::new(1001);
        set_window_spaces_override(wsid, Some(vec![home().get()]));
        reactor.add_test_window(wid, wsid, Some(home()), screen());
        reactor.state.windows.window_mut(wid).unwrap().info.title = "Main".into();
        let workspace = reactor.test_workspace(home(), 0);
        assert!(reactor.assign_test_window_to_workspace(home(), wid, workspace));
        reactor.handle_test_layout_event(LayoutEvent::WindowAdded(home(), wid));
        reactor.handle_event(space_state_event_with(
            vec![screen()],
            vec![Some(shown())],
            owns_both,
        ));
        set_window_spaces_override(wsid, None);
        reactor
    }

    /// The app relaunches as pid 20 and brings back a window titled `title`
    /// at `frame`, which macOS puts on `shown`.
    fn relaunch_with(reactor: &mut Reactor, title: &str, frame: CGRect) -> WindowServerId {
        let wsid = WindowServerId::new(2001);
        set_window_spaces_override(wsid, Some(vec![shown().get()]));
        let (tx, _rx) = crate::actor::channel();
        reactor.handle_event(Event::ApplicationLaunched {
            pid: 20,
            info: AppInfo {
                bundle_id: Some(BUNDLE.into()),
                localized_name: Some("Relaunching".into()),
            },
            handle: AppThreadHandle::new_for_test(tx),
            is_frontmost: false,
            main_window: None,
            visible_windows: vec![(
                WindowId::new(20, 1),
                make_window_info(frame, Some(wsid), title, Some(BUNDLE)),
            )],
            window_server_info: Vec::new(),
        });
        wsid
    }

    #[test]
    fn a_relaunched_apps_window_is_sent_back_to_its_desktop() {
        let mut reactor = reactor_with_window_on_home();
        reactor.handle_event(Event::ApplicationThreadTerminated(10));
        let wsid = relaunch_with(&mut reactor, "Main", screen());
        assert_eq!(sa::window_moves(), vec![(wsid.as_u32(), home().get())]);
        // Filed on its own desktop, though every reading of where it is was
        // taken before the move and still says the shown one.
        assert_eq!(
            reactor.assigned_space_for_window_id(WindowId::new(20, 1)),
            Some(home())
        );
        set_window_spaces_override(wsid, None);
    }

    /// Sleep and the lock screen reach the relaunch clock, both edges.
    #[test]
    fn sleep_and_lock_stop_the_relaunch_clock() {
        let mut reactor = reactor_with_window_on_home();
        for (away, back, field) in [
            (Event::SystemWillSleep, Event::SystemWoke, "asleep"),
            (
                Event::SessionDidResignActive,
                Event::SessionDidBecomeActive,
                "locked",
            ),
        ] {
            let read = |reactor: &Reactor| match field {
                "asleep" => reactor.relaunch.away.asleep,
                _ => reactor.relaunch.away.locked,
            };
            reactor.handle_event(away);
            assert!(read(&reactor), "{field}");
            reactor.handle_event(back);
            assert!(!read(&reactor), "{field}");
        }
        assert_eq!(reactor.relaunch.away.periods.len(), 2);
    }

    #[test]
    fn a_window_the_old_process_closed_on_its_way_out_is_sent_back_too() {
        let mut reactor = reactor_with_window_on_home();
        reactor.handle_event(Event::WindowDestroyed(WindowId::new(10, 1)));
        reactor.handle_event(Event::ApplicationThreadTerminated(10));
        let wsid = relaunch_with(&mut reactor, "Main", screen());
        assert_eq!(sa::window_moves(), vec![(wsid.as_u32(), home().get())]);
        set_window_spaces_override(wsid, None);
    }

    #[test]
    fn a_new_window_of_another_title_stays_where_it_opened() {
        let mut reactor = reactor_with_window_on_home();
        reactor.handle_event(Event::ApplicationThreadTerminated(10));
        let wsid = relaunch_with(&mut reactor, "Something else", screen());
        assert!(sa::window_moves().is_empty());
        set_window_spaces_override(wsid, None);
    }

    #[test]
    fn an_app_launched_while_the_old_one_still_runs_is_not_a_relaunch() {
        let mut reactor = reactor_with_window_on_home();
        let wsid = relaunch_with(&mut reactor, "Main", screen());
        assert!(sa::window_moves().is_empty());
        set_window_spaces_override(wsid, None);
    }

    #[test]
    fn a_window_back_on_another_display_is_left_there() {
        let mut reactor = reactor_with_window_on_home();
        reactor.handle_event(Event::ApplicationThreadTerminated(10));
        let elsewhere = CGRect::new(CGPoint::new(3000., 0.), CGSize::new(800., 600.));
        let wsid = relaunch_with(&mut reactor, "Main", elsewhere);
        assert!(sa::window_moves().is_empty());
        set_window_spaces_override(wsid, None);
    }
}
