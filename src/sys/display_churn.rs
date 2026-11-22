//! How recently the displays changed, for the fork's display record.
//!
//! Upstream v0.8.6 moved display-churn state into the spaces actor, which
//! gates everything on stable topology revisions. What the fork still needs
//! from here is the two clocks: when rift last finished handling a display
//! change, and when the window server last moved windows for one. The spaces
//! actor feeds `note_began` and `note_ended` (docs/upstream-sync-plan.md, (b)
//! step 2): a change begins at a reconfiguration that changes a display, or
//! at a snapshot whose physical topology differs, and ends when the
//! reconciliation that follows is finished.

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

static DISPLAY_CHURN_ACTIVE: AtomicBool = AtomicBool::new(false);

static LAST_ENDED: std::sync::Mutex<Option<std::time::Instant>> = std::sync::Mutex::new(None);

/// A display change has started: the window server announced one, or the
/// physical display set moved.
pub fn note_began() { DISPLAY_CHURN_ACTIVE.store(true, Ordering::SeqCst); }

/// The display change rift was handling is over.
pub fn note_ended() {
    if let Ok(mut ended) = LAST_ENDED.lock() {
        *ended = Some(std::time::Instant::now());
    }
    DISPLAY_CHURN_ACTIVE.store(false, Ordering::SeqCst);
}

pub fn is_active() -> bool { DISPLAY_CHURN_ACTIVE.load(Ordering::SeqCst) }

/// How long ago a display change was last in progress: zero while one is,
/// otherwise the nearer of when rift last finished handling one and when the
/// window server last moved windows for one. Neither alone is enough. The
/// window server's clock did not move for a monitor swapped for another
/// (`hot-swap`), and rift's own misses the reshuffling the window server does
/// after rift has finished.
pub fn since_display_change() -> Option<Duration> {
    #[cfg(test)]
    return since_windows_last_moved();
    #[allow(unreachable_code)]
    {
        let ours = LAST_ENDED.lock().ok().and_then(|ended| ended.map(|at| at.elapsed()));
        nearest_display_change(is_active(), ours, since_windows_last_moved())
    }
}

fn nearest_display_change(
    active: bool,
    since_ours: Option<Duration>,
    since_window_server: Option<Duration>,
) -> Option<Duration> {
    if active {
        return Some(Duration::ZERO);
    }
    match (since_ours, since_window_server) {
        (Some(a), Some(b)) => Some(a.min(b)),
        (a, b) => a.or(b),
    }
}

#[repr(C)]
struct MachTimebase {
    numer: u32,
    denom: u32,
}

unsafe extern "C" {
    fn mach_absolute_time() -> u64;
    fn mach_timebase_info(info: *mut MachTimebase) -> std::ffi::c_int;
}

#[cfg(test)]
thread_local! {
    static TEST_SINCE_WINDOWS_LAST_MOVED: std::cell::RefCell<Option<Duration>> =
        const { std::cell::RefCell::new(None) };
}

/// What `since_windows_last_moved` answers under test, instead of asking the
/// window server about the machine the tests run on.
#[cfg(test)]
pub fn set_since_windows_last_moved(since: Option<Duration>) {
    TEST_SINCE_WINDOWS_LAST_MOVED.with(|cell| *cell.borrow_mut() = since);
}

/// How long ago the window server last moved windows between desktops for a
/// display reconfiguration, by its own clock. `None` if it never has.
///
/// The spaces actor tracks the reconfigurations rift is told about; this is
/// the window server's own account of when it last acted on one. That
/// distinction matters because the window server keeps reshuffling after the
/// event that announced the change has been handled and the topology has
/// settled — it reaps desktops seconds later — so this is the only honest
/// answer to whether something that just happened to the desktops was its
/// doing or the user's.
pub fn since_windows_last_moved() -> Option<Duration> {
    #[cfg(test)]
    return TEST_SINCE_WINDOWS_LAST_MOVED.with(|cell| *cell.borrow());
    #[allow(unreachable_code)]
    unsafe {
        let at = crate::sys::skylight::SLSGetDisplayReconfigureTimeWhenWindowsLastMoved();
        if at == 0 {
            return None;
        }
        let mut timebase = MachTimebase { numer: 0, denom: 0 };
        if mach_timebase_info(&mut timebase) != 0 || timebase.denom == 0 {
            return None;
        }
        let ticks = mach_absolute_time().saturating_sub(at);
        let nanos = ticks as u128 * timebase.numer as u128 / timebase.denom as u128;
        Some(Duration::from_nanos(nanos.min(u64::MAX as u128) as u64))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_display_change_is_as_recent_as_either_clock_says() {
        let s = Duration::from_secs;
        assert_eq!(
            nearest_display_change(true, None, Some(s(60))),
            Some(Duration::ZERO)
        );
        // The window server's clock stood still for a monitor swapped for
        // another; rift's own end of the change still counts.
        assert_eq!(
            nearest_display_change(false, Some(s(1)), Some(s(600))),
            Some(s(1))
        );
        assert_eq!(
            nearest_display_change(false, Some(s(600)), Some(s(2))),
            Some(s(2))
        );
        assert_eq!(nearest_display_change(false, Some(s(3)), None), Some(s(3)));
        assert_eq!(nearest_display_change(false, None, None), None);
    }
}
