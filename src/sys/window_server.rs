#[cfg(test)]
use std::cell::RefCell;
use std::ffi::{CStr, c_int};
use std::num::NonZeroU32;
use std::ptr::NonNull;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use cgs::compositor::{G_CONNECTION, main_connection};
use nix::libc::{RTLD_DEFAULT, dlsym};
use objc2_app_kit::NSWindowLevel;
use objc2_application_services::AXError;
use objc2_core_foundation::{
    CFArray, CFBoolean, CFDictionary, CFNumber, CFRetained, CFString, CFType, CGPoint, CGRect,
    CGSize, Type, kCFBooleanTrue,
};
use objc2_core_graphics::{
    CGError, CGWindowID, CGWindowListCopyWindowInfo, CGWindowListOption, kCGNullWindowID,
    kCGWindowAlpha, kCGWindowBounds, kCGWindowLayer, kCGWindowName, kCGWindowOwnerName,
    kCGWindowOwnerPID,
};
use once_cell::sync::Lazy;
use serde::{Deserialize, Serialize};

use super::geometry::{CGRectDef, CGSizeDef};
use crate::actor::app::WindowId;
#[cfg(test)]
use crate::common::collections::{HashMap, HashSet};
use crate::sys::app::pid_t;
use crate::sys::axuielement::{AXUIElement, Error as AxError};
#[cfg(not(test))]
use crate::sys::geometry::CGRectExt;
use crate::sys::mach::mach_get_window_sub_level;
use crate::sys::process::ProcessSerialNumber;
use crate::sys::screen::{ScreenInfo, SpaceId};
use crate::sys::skylight::*;
use crate::sys::{cg_ok, trace};

static LAST_WINDOWSERVER_ACTIVITY_US: AtomicU64 = AtomicU64::new(0);
#[cfg(test)]
thread_local! {
    static TEST_FAILED_SPACE_QUERIES: RefCell<HashSet<u64>> = RefCell::new(HashSet::default());
    static TEST_SPACE_WINDOW_LIST_OVERRIDE: RefCell<Option<Vec<u32>>> = const { RefCell::new(None) };
    static TEST_SPACE_WINDOW_LIST_BY_SPACE_OVERRIDE: RefCell<HashMap<u64, Vec<u32>>> = RefCell::new(HashMap::default());
    static TEST_WINDOW_SPACE_QUERY_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static TEST_WINDOW_ORDER_QUERY_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    static TEST_WINDOW_SPACES_OVERRIDE: RefCell<HashMap<u32, Vec<u64>>> = RefCell::new(HashMap::default());
    static TEST_WINDOW_ORDERED_IN_OVERRIDE: RefCell<HashMap<u32, bool>> = RefCell::new(HashMap::default());
    static TEST_WINDOW_PARENT_OVERRIDE: RefCell<HashMap<u32, u32>> = RefCell::new(HashMap::default());
    /// What `app_window_suitability` answers; without an entry it says
    /// unsuitable, the inert answer, which retires any window an inventory
    /// omits.
    static TEST_WINDOW_SUITABILITY_OVERRIDE: RefCell<HashMap<u32, bool>> = RefCell::new(HashMap::default());
    /// Ids the window server has forgotten. `get_window` fabricates a record for
    /// any id in tests, so this is how a test says "this window is really gone".
    static TEST_WINDOW_GONE_OVERRIDE: RefCell<HashSet<u32>> = RefCell::new(HashSet::default());
    /// What `visible_spaces` answers; without one it says nothing is shown.
    static TEST_VISIBLE_SPACES_OVERRIDE: RefCell<Option<Vec<u64>>> = const { RefCell::new(None) };
    /// What `key_focused_window` answers, per space; without an entry it says
    /// nothing has focus there.
    static TEST_KEY_FOCUSED_WINDOW_OVERRIDE: RefCell<HashMap<u64, WindowId>> = RefCell::new(HashMap::default());
    /// How many times `focus_desktop_window` was asked to focus a desktop.
    static TEST_FOCUS_DESKTOP_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

pub const WINDOWSERVER_QUIET_US: u64 = 350_000;
#[cfg_attr(test, allow(dead_code))]
const EFFECTIVELY_INVISIBLE_WINDOW_ALPHA: f32 = 0.01;

#[derive(PartialEq, Eq, PartialOrd, Ord, Hash, Debug, Clone, Copy, Serialize, Deserialize)]
pub struct WindowServerId(pub CGWindowID);

impl WindowServerId {
    #[inline]
    pub fn new(id: CGWindowID) -> Self { Self(id) }

    #[inline]
    pub fn as_u32(self) -> u32 { self.0 }

    #[inline]
    pub fn as_nonzero(self) -> Option<NonZeroU32> { NonZeroU32::new(self.0) }
}

impl From<WindowServerId> for u32 {
    #[inline]
    fn from(id: WindowServerId) -> Self { id.0 }
}

impl TryFrom<&AXUIElement> for WindowServerId {
    type Error = AxError;

    fn try_from(element: &AXUIElement) -> Result<Self, Self::Error> {
        let mut id = 0;
        let res = unsafe { _AXUIElementGetWindow(element.raw_ptr().as_ptr(), &mut id) };
        if res != AXError::Success {
            return Err(AxError::Ax(res));
        }
        if id == 0 {
            return Err(AxError::NotFound);
        }
        Ok(Self(id))
    }
}

impl From<WindowId> for WindowServerId {
    fn from(id: WindowId) -> Self { Self(id.idx.into()) }
}

#[inline]
fn now_us() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default().as_micros() as u64
}

pub fn note_windowserver_activity(wsid: u32) {
    LAST_WINDOWSERVER_ACTIVITY_US.store(now_us(), Ordering::SeqCst);
    // Keep this trace low-cost; it's only used to stabilize display churn.
    tracing::trace!(wsid, "windowserver activity");
}

pub fn windowserver_quiet_for_us(quiet_us: u64) -> bool {
    let last = LAST_WINDOWSERVER_ACTIVITY_US.load(Ordering::SeqCst);
    if last == 0 {
        return true;
    }
    now_us().saturating_sub(last) >= quiet_us
}

#[inline]
fn cf_array_from_ids(ids: &[WindowServerId]) -> CFRetained<CFArray<CFNumber>> {
    if let [id] = ids {
        let number = CFNumber::new_i64(id.as_u32() as i64);
        return CFArray::from_retained_objects(std::slice::from_ref(&number));
    }
    let nums: Vec<CFRetained<CFNumber>> =
        ids.iter().map(|w| CFNumber::new_i64(w.as_u32() as i64)).collect();
    CFArray::from_retained_objects(&nums)
}

#[inline]
fn cf_array_from_u64s(ids: &[u64]) -> CFRetained<CFArray<CFNumber>> {
    if let [id] = ids {
        let number = CFNumber::new_i64(*id as i64);
        return CFArray::from_retained_objects(std::slice::from_ref(&number));
    }
    let nums: Vec<CFRetained<CFNumber>> =
        ids.iter().map(|&id| CFNumber::new_i64(id as i64)).collect();
    CFArray::from_retained_objects(&nums)
}

pub struct WindowIterator {
    iter: *mut CFType,
}

impl WindowIterator {
    pub fn new(ids: &[WindowServerId]) -> Option<Self> {
        if ids.is_empty() {
            return None;
        }
        let cf_numbers = cf_array_from_ids(ids);
        Self::new_from_cfarray(CFRetained::as_ptr(&cf_numbers).as_ptr(), 0)
    }

    /// `flags` controls optional result decoding; bit 0 requests window titles.
    fn new_from_cfarray(cf_numbers: *mut CFArray<CFNumber>, flags: c_int) -> Option<Self> {
        let query = unsafe { SLSWindowQueryWindows(*G_CONNECTION, cf_numbers, flags) };
        if query.is_null() {
            return None;
        }
        let iter = unsafe { SLSWindowQueryResultCopyWindows(query) };
        unsafe { CFRelease(query) };
        if iter.is_null() {
            return None;
        }
        Self::from_owned_iterator(iter)
    }

    fn from_owned_iterator(iter: *mut CFType) -> Option<Self> {
        if iter.is_null() {
            return None;
        }
        let iterator = Self { iter };
        // Settle the SLS iterator before its first Advance. Some reply shapes
        // otherwise produce a valid iterator that initially appears empty.
        let _ = iterator.count();
        Some(iterator)
    }

    #[inline]
    pub fn count(&self) -> i32 { unsafe { SLSWindowIteratorGetCount(self.iter) } }

    #[inline]
    pub fn advance<'a>(&'a self) -> Option<&'a Self> {
        if unsafe { SLSWindowIteratorAdvance(self.iter) } {
            return Some(self);
        }

        None
    }

    #[inline]
    pub fn window_id(&self) -> u32 { unsafe { SLSWindowIteratorGetWindowID(self.iter) } }

    #[inline]
    pub fn level(&self) -> i32 { unsafe { SLSWindowIteratorGetLevel(self.iter) } }

    #[inline]
    pub fn pid(&self) -> i32 { unsafe { SLSWindowIteratorGetPID(self.iter) } }

    #[inline]
    pub fn parent_id(&self) -> u32 { unsafe { SLSWindowIteratorGetParentID(self.iter) } }

    #[inline]
    pub fn bounds(&self) -> CGRect { unsafe { SLSWindowIteratorGetBounds(self.iter) } }

    #[inline]
    pub fn alpha(&self) -> f32 { unsafe { SLSWindowIteratorGetAlpha(self.iter) } }

    #[inline]
    #[allow(dead_code)]
    pub fn tags(&self) -> u64 { unsafe { SLSWindowIteratorGetTags(self.iter) } }

    #[inline]
    #[allow(dead_code)]
    pub fn attributes(&self) -> u64 { unsafe { SLSWindowIteratorGetAttributes(self.iter) } }

    #[inline]
    pub fn constraints(&self) -> (CGSize, CGSize) {
        let mut min = CGSize::ZERO;
        let mut max = CGSize::ZERO;
        let mut cur = CGSize::ZERO;
        unsafe { SLSWindowIteratorGetConstraints(self.iter, &mut min, &mut max, &mut cur) };

        if min.width == 0.0 && min.height == 0.0 && max.width == 0.0 && max.height == 0.0 {
            unsafe {
                SLSPackagesGetWindowConstraints(
                    *G_CONNECTION,
                    self.window_id(),
                    &mut min,
                    &mut max,
                    &mut cur,
                )
            };
        }

        (min, max)
    }
}

pub fn window_title(id: WindowServerId) -> Option<(i32, String)> {
    let ids = cf_array_from_ids(&[id]);
    let query = WindowIterator::new_from_cfarray(CFRetained::as_ptr(&ids).as_ptr(), 1)?;
    query.advance()?;
    if query.window_id() != id.as_u32() {
        return None;
    }
    let title = NonNull::new(unsafe { SLSWindowIteratorCopyTitle(query.iter) })?;
    Some((query.pid(), unsafe { CFRetained::from_raw(title) }.to_string()))
}

impl Drop for WindowIterator {
    fn drop(&mut self) { unsafe { CFRelease(self.iter) } }
}

/// Server-side filter for `SLSWindowQueryRun`.
///
/// Unlike [`WindowIterator`], this describes which windows WindowServer should
/// materialize. Results are returned in native z-order.
#[derive(Debug, Clone, Copy)]
struct WindowQueryFilter<'a> {
    owner: i32,
    spaces: &'a [u64],
    space_list_options: i32,
    window_list_options: i32,
    query_flags: i32,
    include_tags: u64,
    exclude_tags: u64,
}

#[derive(Clone, Copy)]
struct WindowQueryKeys {
    owner: usize,
    spaces: usize,
    space_options: usize,
    window_options: usize,
    include_tags: usize,
    exclude_tags: usize,
}

fn resolve_window_query_key(name: &CStr) -> Option<usize> {
    let slot = unsafe { dlsym(RTLD_DEFAULT, name.as_ptr()) };
    if slot.is_null() {
        return None;
    }
    let key = unsafe { *(slot.cast::<*mut CFString>()) };
    (!key.is_null()).then_some(key as usize)
}

static WINDOW_QUERY_KEYS: Lazy<Option<WindowQueryKeys>> = Lazy::new(|| {
    Some(WindowQueryKeys {
        owner: resolve_window_query_key(c"SLSWindowQueryKeyOwner")?,
        spaces: resolve_window_query_key(c"SLSWindowQueryKeySpaces").unwrap_or(0),
        space_options: resolve_window_query_key(c"SLSWindowQueryKeySpaceListOptions").unwrap_or(0),
        // This key appeared later than the core query API. A missing value is
        // represented by zero and simply leaves the server default in place.
        window_options: resolve_window_query_key(c"SLSWindowQueryKeyWorkspaceWindowListOptions")
            .unwrap_or(0),
        include_tags: resolve_window_query_key(c"SLSWindowQueryKeyIncludeTags")?,
        exclude_tags: resolve_window_query_key(c"SLSWindowQueryKeyExcludeTags")?,
    })
});

unsafe fn set_window_query_value<T: Type>(query: *mut CFType, key: usize, value: &CFRetained<T>) {
    if key != 0 {
        unsafe {
            SLSWindowQuerySetValue(
                query,
                key as *mut CFString,
                CFRetained::as_ptr(value).as_ptr().cast::<CFType>(),
            )
        };
    }
}

/// Run a native, server-side window query and return its z-ordered iterator.
fn window_query_run(filter: &WindowQueryFilter<'_>) -> Option<WindowIterator> {
    let keys = (*WINDOW_QUERY_KEYS)?;
    let uses_explicit_spaces = !filter.spaces.is_empty();
    if (uses_explicit_spaces && keys.spaces == 0)
        || (!uses_explicit_spaces && keys.space_options == 0)
    {
        return None;
    }

    let query = unsafe { SLSWindowQueryCreate(std::ptr::null_mut()) };
    if query.is_null() {
        return None;
    }

    let owner = CFNumber::new_i32(filter.owner);
    let include_tags = CFNumber::new_i64(filter.include_tags as i64);
    let exclude_tags = CFNumber::new_i64(filter.exclude_tags as i64);
    let window_options =
        (keys.window_options != 0).then(|| CFNumber::new_i32(filter.window_list_options));
    unsafe {
        set_window_query_value(query, keys.owner, &owner);
        set_window_query_value(query, keys.include_tags, &include_tags);
        set_window_query_value(query, keys.exclude_tags, &exclude_tags);
        if let Some(window_options) = &window_options {
            set_window_query_value(query, keys.window_options, window_options);
        }
    }

    let space_array = uses_explicit_spaces.then(|| cf_array_from_u64s(filter.spaces));
    let space_options =
        (!uses_explicit_spaces).then(|| CFNumber::new_i32(filter.space_list_options));
    unsafe {
        if let Some(space_array) = &space_array {
            set_window_query_value(query, keys.spaces, space_array);
        } else if let Some(space_options) = &space_options {
            set_window_query_value(query, keys.space_options, space_options);
        }
    }

    let result = unsafe { SLSWindowQueryRun(*G_CONNECTION, query, filter.query_flags) };
    let iterator = if result.is_null() {
        std::ptr::null_mut()
    } else {
        unsafe { SLSWindowQueryResultCopyWindows(result) }
    };
    unsafe {
        if !result.is_null() {
            CFRelease(result);
        }
        CFRelease(query);
    }
    WindowIterator::from_owned_iterator(iterator)
}

#[derive(Debug, Clone, Serialize, Deserialize, Copy)]
#[allow(unused)]
pub struct WindowServerInfo {
    pub id: WindowServerId,
    pub pid: pid_t,
    pub layer: i32,
    #[serde(with = "CGRectDef")]
    pub frame: CGRect,
    #[serde(with = "CGSizeDef")]
    pub min_frame: CGSize,
    #[serde(with = "CGSizeDef")]
    pub max_frame: CGSize,
}

/// Global CG on-screen window snapshot.
///
/// This is intentionally *not* space-aware and should not be used for ordinary
/// reactor/spaces reconciliation. Native-space truth comes from the spaces actor
/// via `space_window_list_for_connection(...)`.
/// Returns whether Mission Control's Dock-owned layer-18 overlay is still
/// visible in the global on-screen window list.
///
/// This intentionally uses the global CG on-screen snapshot because the signal
/// we want is the presence of the Dock's Mission Control UI itself, not
/// ordinary native-space membership.
pub fn mission_control_dock_overlay_visible() -> bool {
    #[cfg(test)]
    if let Some(override_value) =
        TEST_MISSION_CONTROL_DOCK_OVERLAY_VISIBLE.with(|value| *value.borrow())
    {
        return override_value;
    }

    const MISSION_CONTROL_DOCK_LAYER: i64 = 18;

    get_visible_windows_raw::<CFDictionary<CFString, CFType>>()
        .iter()
        .any(|window| {
            if window.get(unsafe { kCGWindowName }).is_some() {
                return false;
            }

            let Some(owner_name) = get_string(&window, unsafe { kCGWindowOwnerName }) else {
                return false;
            };
            if owner_name != "Dock" {
                return false;
            }

            get_num(&window, unsafe { kCGWindowLayer }) == Some(MISSION_CONTROL_DOCK_LAYER)
        })
}

/// Frames of `pid`'s on-screen windows above the normal level, the ones a
/// third-party dock draws. Global, like the overlay check above: the dock
/// shows on every desktop, and what matters is whether it is showing now.
pub fn onscreen_raised_windows(pid: pid_t) -> Vec<CGRect> {
    live_answer(
        || {
            get_visible_windows_raw::<CFDictionary<CFString, CFType>>()
                .iter()
                .filter(|window| {
                    get_num(window, unsafe { kCGWindowOwnerPID }) == Some(pid as i64)
                        && get_num(window, unsafe { kCGWindowLayer }).is_some_and(|l| l > 0)
                        && get_f64(window, unsafe { kCGWindowAlpha }).is_some_and(|a| a > 0.0)
                })
                .filter_map(|window| {
                    let bounds = window.get(unsafe { kCGWindowBounds })?;
                    let mut frame = CGRect::default();
                    let ok = unsafe {
                        CGRectMakeWithDictionaryRepresentation(
                            CFRetained::as_ptr(&bounds).as_ptr().cast(),
                            &mut frame,
                        )
                    };
                    ok.then_some(frame)
                })
                .collect()
        },
        Vec::new,
    )
}

/// The window server's answer, except under test, where `inert` stands in.
///
/// Same reasoning as [`window_spaces`], and the same rule for every question
/// below it: tests invent window and space ids, so a live answer is either
/// meaningless or — when an invented id collides with something real on the
/// machine running the suite — decides the test. It is also unsafe in the
/// plainest sense. The suite runs its tests on many threads at once, and a
/// headless CI runner has aborted the whole binary partway through when two
/// of them drove SkyLight's window-management bridge concurrently. A test
/// that needs an answer here states it with an override.
#[inline]
fn live_answer<T>(live: impl FnOnce() -> T, inert: impl FnOnce() -> T) -> T {
    #[cfg(test)]
    {
        let _ = live;
        return inert();
    }
    #[cfg(not(test))]
    {
        let _ = inert;
        live()
    }
}

/// Read tags without treating a failed query as an empty mask.
pub fn window_tags(id: WindowServerId) -> Option<u64> {
    trace::observe("window_tags", id.as_u32(), || {
        live_answer(
            || {
                let query = WindowIterator::new(&[id])?;
                (query.count() == 1)
                    .then(|| query.advance().map(|window| window.tags()))
                    .flatten()
            },
            || None,
        )
    })
}

pub fn window_parent(id: WindowServerId) -> Option<WindowServerId> {
    #[cfg(test)]
    if let Some(parent) =
        TEST_WINDOW_PARENT_OVERRIDE.with(|parents| parents.borrow().get(&id.as_u32()).copied())
    {
        return Some(WindowServerId::new(parent));
    }

    trace::observe("window_parent", id.as_u32(), || {
        live_answer(
            || {
                let query = WindowIterator::new(&[id])?;
                if query.count() == 1 {
                    let p = query.advance()?.parent_id();
                    (p != 0).then_some(p)
                } else {
                    None
                }
            },
            || None,
        )
    })
    .map(WindowServerId::new)
}

pub fn window_is_sticky(id: WindowServerId) -> bool {
    trace::observe("window_is_sticky", id.as_u32(), || {
        live_answer(|| window_is_sticky_raw(id), || false)
    })
}

fn window_is_sticky_raw(id: WindowServerId) -> bool {
    let cf_windows = cf_array_from_ids(&[id]);
    let space_list_ref = unsafe {
        SLSCopySpacesForWindows(*G_CONNECTION, 0x7, CFRetained::as_ptr(&cf_windows).as_ptr())
    };
    let Some(space_list_ref) = NonNull::new(space_list_ref) else {
        return false;
    };
    let spaces_cf: CFRetained<CFArray<CFNumber>> = unsafe { CFRetained::from_raw(space_list_ref) };
    spaces_cf.len() > 1
}

pub fn window_spaces(id: WindowServerId) -> Vec<crate::sys::screen::SpaceId> {
    // Under test the window server is never asked. Tests invent window ids, and
    // on a developer's Mac an invented id is liable to collide with a real
    // window, which then answers with its own space and decides the test: the
    // suite passed where nothing owned the id and failed where something did.
    // A test that needs an answer here states it with the override.
    #[cfg(test)]
    TEST_WINDOW_SPACE_QUERY_COUNT.with(|count| count.set(count.get() + 1));
    #[cfg(test)]
    {
        return TEST_WINDOW_SPACES_OVERRIDE
            .with(|spaces| spaces.borrow().get(&id.as_u32()).cloned())
            .unwrap_or_default()
            .into_iter()
            .map(crate::sys::screen::SpaceId::new)
            .collect();
    }

    #[cfg(not(test))]
    trace::observe("window_spaces", id.as_u32(), || window_spaces_raw(id))
        .into_iter()
        .map(crate::sys::screen::SpaceId::new)
        .collect()
}

#[cfg(not(test))]
fn window_spaces_raw(id: WindowServerId) -> Vec<u64> {
    let cf_windows = cf_array_from_ids(&[id]);
    let space_list_ref = unsafe {
        SLSCopySpacesForWindows(*G_CONNECTION, 0x7, CFRetained::as_ptr(&cf_windows).as_ptr())
    };
    let Some(space_list_ref) = NonNull::new(space_list_ref) else {
        return Vec::new();
    };

    let spaces_cf: CFRetained<CFArray<CFNumber>> = unsafe { CFRetained::from_raw(space_list_ref) };
    spaces_cf
        .iter()
        .filter_map(|num| num.as_i64())
        .filter_map(|value| u64::try_from(value).ok())
        .filter(|value| *value != 0)
        .collect()
}

pub fn window_space(id: WindowServerId) -> Option<crate::sys::screen::SpaceId> {
    let spaces = window_spaces(id);
    // SLSCopySpacesForWindows can return multiple space IDs for a window during
    // Mission Control or fullscreen transitions — the window's real home space plus
    // a transient fullscreen space. Prefer any user space (type 0) in the list so
    // that Desktop windows are not misidentified as belonging to a fullscreen space.
    spaces
        .iter()
        .copied()
        .find(|s| space_is_user(s.get()))
        .or_else(|| spaces.into_iter().next())
}

pub fn window_ordered_in(id: WindowServerId) -> Option<bool> {
    #[cfg(test)]
    if let Some(ordered) = TEST_WINDOW_ORDERED_IN_OVERRIDE
        .with(|override_ordered| override_ordered.borrow().get(&id.as_u32()).copied())
    {
        return Some(ordered);
    }

    trace::observe("window_ordered_in", id.as_u32(), || {
        live_answer(
            || {
                let mut ordered: u8 = 0;
                cg_ok(unsafe { SLSWindowIsOrderedIn(*G_CONNECTION, id.as_u32(), &mut ordered) })
                    .ok()
                    .map(|_| ordered != 0)
            },
            || None,
        )
    })
}

pub fn window_is_ordered_in(id: WindowServerId) -> bool { window_ordered_in(id).unwrap_or(false) }

/// WindowServer's front-to-back order, including parked windows.
/// Used only when rebuilding a spatial inventory, never during camera motion.
pub(crate) fn stacking_order() -> Vec<WindowServerId> {
    let list = get_windows_raw::<CFDictionary<CFString, CFType>>(
        CGWindowListOption::OptionAll,
        kCGNullWindowID,
    );
    list.iter()
        .filter_map(|entry| get_num(&entry, unsafe { objc2_core_graphics::kCGWindowNumber }))
        .filter_map(|id| u32::try_from(id).ok())
        .map(WindowServerId::new)
        .collect()
}

fn get_windows_raw<T: Type>(
    options: CGWindowListOption,
    relative_to_window: CGWindowID,
) -> CFRetained<CFArray<T>> {
    unsafe {
        // TODO: cgwindowlistcopywindowinfo does not appear to order windows properly
        // SAFETY: this will almost always return (pre objc2 was not a result and just a cfarray)
        if let Some(windows) = CGWindowListCopyWindowInfo(options, relative_to_window) {
            CFRetained::cast_unchecked(windows)
        } else {
            CFArray::empty()
        }
    }
}

fn get_visible_windows_raw<T: Type>() -> CFRetained<CFArray<T>> {
    get_windows_raw(
        CGWindowListOption::OptionOnScreenOnly | CGWindowListOption::ExcludeDesktopElements,
        kCGNullWindowID,
    )
}

#[cfg(test)]
pub fn set_window_gone_override(id: WindowServerId, gone: bool) {
    TEST_WINDOW_GONE_OVERRIDE.with(|override_gone| {
        let mut override_gone = override_gone.borrow_mut();
        if gone {
            override_gone.insert(id.as_u32());
        } else {
            override_gone.remove(&id.as_u32());
        }
    });
}

#[cfg(test)]
fn window_is_gone_in_test(id: WindowServerId) -> bool {
    TEST_WINDOW_GONE_OVERRIDE.with(|override_gone| override_gone.borrow().contains(&id.as_u32()))
}

#[cfg(test)]
pub fn get_windows(ids: &[WindowServerId]) -> Vec<WindowServerInfo> {
    ids.iter()
        .filter(|&&id| !window_is_gone_in_test(id))
        .map(|&id| WindowServerInfo {
            id,
            pid: 1234,
            layer: 0,
            frame: CGRect::new(CGPoint::new(0.0, 0.0), CGSize::new(800.0, 600.0)),
            min_frame: CGSize::ZERO,
            max_frame: CGSize::ZERO,
        })
        .collect()
}

#[cfg(not(test))]
pub fn get_windows(ids: &[WindowServerId]) -> Vec<WindowServerInfo> {
    let Some(query) = WindowIterator::new(ids) else {
        return Vec::new();
    };

    let mut out = Vec::with_capacity(ids.len());
    while query.advance().is_some() {
        if let Some(info) = window_info_from_query(&query) {
            out.push(info);
        }
    }
    out
}

pub fn get_window(id: WindowServerId) -> Option<WindowServerInfo> {
    trace::observe("get_window", id.as_u32(), || {
        get_window_with_transient_live(id).map(|(info, _)| info)
    })
}

fn get_num(dict: &CFDictionary<CFString, CFType>, key: &'static CFString) -> Option<i64> {
    dict.get(key)?.downcast::<CFNumber>().ok()?.as_i64()
}

fn get_f64(dict: &CFDictionary<CFString, CFType>, key: &'static CFString) -> Option<f64> {
    dict.get(key)?.downcast::<CFNumber>().ok()?.as_f64()
}

fn get_string(dict: &CFDictionary<CFString, CFType>, key: &'static CFString) -> Option<String> {
    Some(dict.get(key)?.downcast::<CFString>().ok()?.to_string())
}

#[cfg(not(test))]
pub fn focus_desktop_window(screen: &ScreenInfo) -> bool {
    let Some(display_uuid) = screen.display_uuid_opt() else {
        return false;
    };
    let uuid = CFString::from_str(display_uuid);
    let displays = CFArray::from_objects(&[&*uuid]);
    let Some(windows) = NonNull::new(unsafe {
        SLSManagedDisplaysCopyRoleWindows(*G_CONNECTION, CFRetained::as_ptr(&displays).as_ptr(), 1)
    }) else {
        return false;
    };
    let windows = unsafe { CFRetained::from_raw(windows) };
    windows.iter().any(|number| {
        let Some(id) = number.as_i64().and_then(|id| u32::try_from(id).ok()) else {
            return false;
        };
        let wsid = WindowServerId::new(id);
        let Some(info) = get_window(wsid) else {
            return false;
        };
        info.layer < 0
            && screen.frame.contains(info.frame.mid())
            && make_key_window(info.pid, wsid).is_ok()
    })
}

/// Counts the call and answers that nothing was focused, so the caller's own
/// bookkeeping stays as it would be on a machine with no desktop window.
#[cfg(test)]
pub fn focus_desktop_window(_screen: &ScreenInfo) -> bool {
    TEST_FOCUS_DESKTOP_CALLS.with(|calls| calls.set(calls.get() + 1));
    false
}

#[cfg(test)]
pub fn focus_desktop_calls() -> usize { TEST_FOCUS_DESKTOP_CALLS.with(std::cell::Cell::get) }

#[cfg_attr(test, allow(dead_code))]
fn window_is_effectively_invisible(alpha: f32, layer: i32) -> bool {
    layer == 0 && alpha <= EFFECTIVELY_INVISIBLE_WINDOW_ALPHA
}

/// Appearance-only metadata and transient classification from one native query.
pub(crate) fn get_window_with_transient(id: WindowServerId) -> Option<(WindowServerInfo, bool)> {
    trace::observe("get_window_with_transient", id.as_u32(), || {
        get_window_with_transient_live(id)
    })
}

fn get_window_with_transient_live(id: WindowServerId) -> Option<(WindowServerInfo, bool)> {
    #[cfg(test)]
    {
        return get_windows(&[id]).into_iter().next().map(|info| (info, false));
    }
    #[cfg(not(test))]
    {
        let query = WindowIterator::new(&[id])?;
        if query.count() != 1 || query.advance().is_none() {
            return None;
        }
        Some((
            window_info_from_query(&query)?,
            native_window_is_transient(
                SLSWindowTags::from_bits_retain(query.tags()),
                query.parent_id(),
            ),
        ))
    }
}

// Tags describe native behavior, not AX roles. In particular DOCUMENT is a
// style bit, and an attached NSPopover can carry it too.
fn native_window_is_transient(tags: SLSWindowTags, parent: u32) -> bool {
    !tags.contains(SLSWindowTags::IGNORE_FOR_EVENTS)
        && (tags.contains(SLSWindowTags::MODAL)
            || (parent != 0
                && tags.contains(SLSWindowTags::ATTACHED)
                && !tags.contains(SLSWindowTags::PREVENTS_ACTIVATION))
            || tags.contains(
                SLSWindowTags::FLOATING
                    | SLSWindowTags::HIDE_ON_DEACTIVATE
                    | SLSWindowTags::IGNORES_CYCLE,
            ))
}

#[cfg_attr(test, allow(dead_code))]
fn window_info_from_query(query: &WindowIterator) -> Option<WindowServerInfo> {
    let layer = query.level();
    if window_is_effectively_invisible(query.alpha(), layer) {
        return None;
    }
    let (min_frame, max_frame) = query.constraints();
    Some(WindowServerInfo {
        id: WindowServerId::new(query.window_id()),
        pid: query.pid() as i32,
        layer,
        frame: query.bounds(),
        min_frame,
        max_frame,
    })
}

#[cfg(test)]
thread_local! {
    static TEST_MISSION_CONTROL_DOCK_OVERLAY_VISIBLE: RefCell<Option<bool>> = const { RefCell::new(None) };
}

/// Find the topmost window at `point`, or the next window below
/// `below_window_id` when given. Returns `(window_id, owner_connection_id)`,
/// or `None` when no window is found.
fn find_window_at_point(point: &mut CGPoint, below_window_id: Option<u32>) -> Option<(u32, i32)> {
    let mut window_point = CGPoint { x: 0.0, y: 0.0 };
    let (mut wid, mut wcid) = (0u32, 0i32);

    let (start_id, direction) = match below_window_id {
        Some(id) => (id as i32, -1),
        None => (0, 1),
    };

    unsafe {
        SLSFindWindowAndOwner(
            *G_CONNECTION,
            start_id,
            direction,
            0,
            point,
            &mut window_point,
            &mut wid,
            &mut wcid,
        );
    }

    (wid != 0).then_some((wid, wcid))
}

fn is_own_window(cid: i32) -> bool { *G_CONNECTION == cid }

/// Settings is Rift's only document window; its sheets are modal windows.
/// Floating surfaces (menus/popovers) and compositor overlays are not targets.
fn is_ignored_own_window(wid: u32, cid: i32) -> bool {
    if !is_own_window(cid) {
        return false;
    }
    let query = WindowIterator::new(&[WindowServerId::new(wid)]);
    let tags = query
        .as_ref()
        .and_then(|q| q.advance())
        .map(|w| SLSWindowTags::from_bits_retain(w.tags()));
    !tags.is_some_and(|tags| tags.intersects(SLSWindowTags::DOCUMENT | SLSWindowTags::MODAL))
}

pub fn get_window_at_point(mut point: CGPoint) -> Option<WindowServerId> {
    trace::observe("window_at_point", trace::point_to(point), || {
        live_answer(
            || {
                let (mut wid, mut cid) = find_window_at_point(&mut point, None)?;
                while is_ignored_own_window(wid, cid) {
                    (wid, cid) = find_window_at_point(&mut point, Some(wid))?;
                }
                Some(wid)
            },
            || None,
        )
    })
    .map(WindowServerId)
}

/// Returns `true` if an application window at normal level or above
/// occludes the given screen point.
///
/// Walks down the window stack at `point`, skipping Rift-owned surfaces except
/// Settings and its sheets. Desktop/wallpaper windows sit well below
/// `NSNormalWindowLevel` and are not considered occluders.
pub fn is_point_occluded_by_external_window(mut point: CGPoint) -> bool {
    use objc2_app_kit::NSNormalWindowLevel;

    let mut hit = find_window_at_point(&mut point, None);

    // Skip other Rift surfaces without looking through Settings or its sheets.
    while let Some((wid, cid)) = hit {
        if !is_ignored_own_window(wid, cid) {
            let level = window_level(wid).unwrap_or(NSWindowLevel::MIN);
            return level >= NSNormalWindowLevel;
        }
        hit = find_window_at_point(&mut point, Some(wid));
    }

    false
}

#[cfg(test)]
thread_local! {
    static TEST_CURSOR_LOCATION_OVERRIDE: RefCell<Option<CGPoint>> = const { RefCell::new(None) };
    static TEST_LIVE_FRAME_OVERRIDE: RefCell<HashMap<u32, CGRect>> = RefCell::new(HashMap::default());
}

#[cfg(test)]
pub fn set_live_frame_override(id: WindowServerId, frame: Option<CGRect>) {
    TEST_LIVE_FRAME_OVERRIDE.with(|cell| {
        let mut map = cell.borrow_mut();
        match frame {
            Some(frame) => {
                map.insert(id.as_u32(), frame);
            }
            None => {
                map.remove(&id.as_u32());
            }
        }
    });
}

/// The window's frame as the window server has it right now. Under test only
/// frames set with `set_live_frame_override` exist; the synthetic records
/// `get_window` fabricates for tests are not frames anyone should lay out by.
pub fn live_window_frame(id: WindowServerId) -> Option<CGRect> {
    #[cfg(test)]
    {
        if let Some(frame) =
            TEST_LIVE_FRAME_OVERRIDE.with(|cell| cell.borrow().get(&id.as_u32()).copied())
        {
            return Some(frame);
        }
        return trace::observe("live_frame", id.as_u32(), || None::<trace::Rect>)
            .map(trace::rect_from);
    }
    #[allow(unreachable_code)]
    trace::observe("live_frame", id.as_u32(), || {
        get_window(id).map(|info| trace::rect_to(info.frame))
    })
    .map(trace::rect_from)
}

#[cfg(test)]
pub fn set_cursor_location_override(point: Option<CGPoint>) {
    TEST_CURSOR_LOCATION_OVERRIDE.with(|cell| *cell.borrow_mut() = point);
}

pub fn current_cursor_location() -> Result<CGPoint, CGError> {
    #[cfg(test)]
    if let Some(point) = TEST_CURSOR_LOCATION_OVERRIDE.with(|cell| *cell.borrow()) {
        return Ok(point);
    }
    trace::observe("cursor", (), || {
        live_answer(
            || {
                let mut point = CGPoint::new(0.0, 0.0);
                cg_ok(unsafe { SLSGetCurrentCursorLocation(*G_CONNECTION, &mut point) })
                    .ok()
                    .map(|_| trace::point_to(point))
            },
            || None,
        )
    })
    .map(trace::point_from)
    .ok_or(CGError::Failure)
}

pub fn window_under_cursor() -> Option<WindowServerId> {
    let point = current_cursor_location().ok()?;
    get_window_at_point(point)
}

#[cfg(test)]
thread_local! {
    static TEST_POINTER_OVER_DOCK: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// Makes `pointer_is_over_dock` answer `value` on this thread, for tests.
#[cfg(test)]
pub fn set_pointer_over_dock_override(value: bool) {
    TEST_POINTER_OVER_DOCK.with(|cell| cell.set(value));
}

/// Whether the pointer sits on the Dock: a tile, the trash, a stack, or one of
/// the menus the Dock puts up over them.
///
/// The Dock owns every one of those windows, so the only question is who owns
/// the window under the pointer. `kCGWindowOwnerName` is the process's own
/// name rather than a localized title, so the comparison holds in every
/// language.
pub fn pointer_is_over_dock() -> bool {
    #[cfg(test)]
    return TEST_POINTER_OVER_DOCK.with(|cell| cell.get());
    #[cfg(not(test))]
    {
        let Ok(point) = current_cursor_location() else {
            return false;
        };
        point_is_on_dock(point)
    }
}

/// Whether `point` lies on the Dock, by the same test.
pub fn point_is_on_dock(point: CGPoint) -> bool {
    #[cfg(test)]
    {
        let _ = point;
        return TEST_POINTER_OVER_DOCK.with(|cell| cell.get());
    }
    #[cfg(not(test))]
    {
        let Some(id) = get_window_at_point(point) else {
            return false;
        };
        window_owner_name(id).is_some_and(|owner| owner == "Dock")
    }
}

/// The name of the process owning a window, as the window server reports it.
#[cfg(not(test))]
fn window_owner_name(id: WindowServerId) -> Option<String> {
    trace::observe("window_owner", id.as_u32(), || {
        get_windows_raw::<CFDictionary<CFString, CFType>>(
            CGWindowListOption::OptionIncludingWindow,
            id.as_u32(),
        )
        .iter()
        .find_map(|window| get_string(&window, unsafe { kCGWindowOwnerName }))
    })
}

#[cfg(test)]
pub fn window_level(wid: u32) -> Option<NSWindowLevel> {
    trace::observe("window_level", wid, || Some(0i64)).map(|level| level as NSWindowLevel)
}

#[cfg(not(test))]
pub fn window_level(wid: u32) -> Option<NSWindowLevel> {
    trace::observe("window_level", wid, || {
        let query = WindowIterator::new(&[WindowServerId::new(wid)])?;
        Some(query.advance()?.level() as i64)
    })
    .map(|level| level as NSWindowLevel)
}

pub fn window_sub_level(wid: u32) -> c_int { unsafe { mach_get_window_sub_level(wid) } }

/// Returns the typed Skylight tags exposed by a window-query iterator.
fn iterator_window_tags(iterator: *mut CFType) -> SLSWindowTags {
    SLSWindowTags::from_bits_retain(unsafe { SLSWindowIteratorGetTags(iterator) })
}

/// Returns whether the tags describe a document or floating app window.
fn tags_match_app_window_role(tags: SLSWindowTags) -> bool {
    tags.contains(SLSWindowTags::DOCUMENT) || tags.contains(SLSWindowTags::FLOATING)
}

/// Returns whether the iterator points at a top-level application window.
fn iterator_window_suitable(iterator: *mut CFType) -> bool {
    let tags = iterator_window_tags(iterator);
    let parent_wid = unsafe { SLSWindowIteratorGetParentID(iterator) };

    // Previous Rust filter also required attribute/high-bit hints plus
    // ATTACHED, IGNORES_CYCLE, and DOCUMENT or (FLOATING && MODAL).
    parent_wid == 0 && tags_match_app_window_role(tags)
}

// credit to yabai
pub fn space_window_list_for_connection(
    spaces: &[u64],
    owner: u32,
    include_minimized: bool,
) -> Vec<u32> {
    try_space_window_list_for_connection(spaces, owner, include_minimized).unwrap_or_default()
}

/// None means the native query failed, not that the Space contains no windows.
#[cfg_attr(test, allow(unreachable_code))]
pub fn try_space_window_list_for_connection(
    spaces: &[u64],
    owner: u32,
    include_minimized: bool,
) -> Option<Vec<u32>> {
    #[cfg(test)]
    TEST_WINDOW_ORDER_QUERY_COUNT.with(|count| count.set(count.get() + 1));
    #[cfg(test)]
    if TEST_FAILED_SPACE_QUERIES
        .with(|failed| spaces.iter().any(|space| failed.borrow().contains(space)))
    {
        return None;
    }
    #[cfg(test)]
    if spaces.len() == 1
        && let Some(override_ids) = TEST_SPACE_WINDOW_LIST_BY_SPACE_OVERRIDE
            .with(|ids| ids.borrow().get(&spaces[0]).cloned())
    {
        let _ = (owner, include_minimized);
        return Some(override_ids);
    }

    // Tests use Space ids such as 1 and 2, which are real Spaces on a desktop:
    // asking the window server lists the machine's own windows, and synthetic
    // windows missing from that list are taken as hidden.
    #[cfg(test)]
    {
        let _ = (spaces, owner, include_minimized);
        return Some(
            TEST_SPACE_WINDOW_LIST_OVERRIDE
                .with(|ids| ids.borrow().clone())
                .unwrap_or_default(),
        );
    }

    // Recorded before upstream told a failed query from an empty one, older
    // traces answer with a bare list, which reads back as `Some`.
    trace::observe(
        "space_window_list",
        (spaces.to_vec(), owner, include_minimized),
        || {
            live_answer(
                || space_window_list_for_connection_raw(spaces, owner, include_minimized),
                || Some(Vec::new()),
            )
        },
    )
}

fn space_window_list_for_connection_raw(
    spaces: &[u64],
    owner: u32,
    include_minimized: bool,
) -> Option<Vec<u32>> {
    let cf_space_array = cf_array_from_u64s(spaces);

    let mut set_tags: u64 = 0;
    let mut clear_tags: u64 = 0;
    let options: u32 = if include_minimized { 0x7 } else { 0x2 };

    let window_list_ref = unsafe {
        SLSCopyWindowsWithOptionsAndTags(
            *G_CONNECTION,
            owner,
            CFRetained::as_ptr(&cf_space_array).as_ptr(),
            options,
            &mut set_tags,
            &mut clear_tags,
        )
    };

    if window_list_ref.is_null() {
        return None;
    }

    let expected = (unsafe { &*window_list_ref }).len() as i32;
    if expected == 0 {
        unsafe { CFRelease(window_list_ref as *mut CFType) };
        return Some(Vec::new());
    }

    let iterator = WindowIterator::new_from_cfarray(window_list_ref, 0);
    unsafe { CFRelease(window_list_ref as *mut CFType) };
    let iterator = iterator?;

    let mut windows = Vec::with_capacity(expected as usize);

    while iterator.advance().is_some() {
        let tags = iterator_window_tags(iterator.iter);
        let parent_id = iterator.parent_id();
        let wid = iterator.window_id();
        // Previous Rust path also checked level, attributes, and
        // fullscreen/minimized tag hints before accepting the window.
        let is_candidate = parent_id == 0 && tags_match_app_window_role(tags);

        if is_candidate {
            windows.push(wid);
        }
    }

    Some(windows)
}

/// Resolve the actual key window on `space` from WindowServer state.
///
/// The key-focus process can differ briefly from the globally frontmost process,
/// especially during rapid focus changes. Scoping the native, z-ordered window
/// list to that process avoids the delayed or missing `AXMainWindow` read used by
/// the application actors. The returned id is intentionally independent of the
/// reactor's tracked-window state so callers can use it to trigger discovery of
/// a newly materialized native tab.
pub fn key_focused_window(space: SpaceId) -> Option<WindowId> {
    #[cfg(test)]
    if let Some(window) =
        TEST_KEY_FOCUSED_WINDOW_OVERRIDE.with(|windows| windows.borrow().get(&space.get()).copied())
    {
        return Some(window);
    }
    trace::observe("key_focused_window", space.get(), || {
        live_answer(
            || key_focused_window_raw(&[space.get()]).map(|wid| (wid.pid, wid.idx.get())),
            || None,
        )
    })
    .and_then(|(pid, idx)| {
        Some(WindowId {
            pid,
            idx: NonZeroU32::new(idx)?,
        })
    })
}

/// The key window regardless of which display holds it: the key-focus
/// process's topmost document window across all of `spaces` in one z-ordered
/// query.
///
/// Scoping the resolution to a single space chosen by `active_space()` is
/// wrong when focus moves between two windows of the same app on different
/// displays: the key-focus *process* does not change, WindowServer's active-
/// display designation lags the click, and the topmost window of the process
/// on the previous display's space is exactly the window the user just left.
pub fn key_focused_window_across(spaces: &[SpaceId]) -> Option<WindowId> {
    let raw: Vec<u64> = spaces.iter().map(|space| space.get()).collect();
    trace::observe("key_focused_window_across", &raw, || {
        live_answer(
            || key_focused_window_raw(&raw).map(|wid| (wid.pid, wid.idx.get())),
            || None,
        )
    })
    .and_then(|(pid, idx)| {
        Some(WindowId {
            pid,
            idx: NonZeroU32::new(idx)?,
        })
    })
}

/// The spaces currently shown, one per display (plus fullscreen spaces).
pub fn visible_spaces() -> Vec<SpaceId> {
    #[cfg(test)]
    if let Some(spaces) = TEST_VISIBLE_SPACES_OVERRIDE.with(|spaces| spaces.borrow().clone()) {
        return spaces.into_iter().map(SpaceId::new).collect();
    }
    trace::observe("visible_spaces", (), || {
        live_answer(visible_spaces_raw, Vec::new)
    })
    .into_iter()
    .map(SpaceId::new)
    .collect()
}

fn visible_spaces_raw() -> Vec<u64> {
    let arr = unsafe { CGSCopySpaces(*G_CONNECTION, CGSSpaceMask::ALL_VISIBLE_SPACES) };
    let Some(arr) = NonNull::new(arr) else {
        return Vec::new();
    };
    let spaces_cf: CFRetained<CFArray<CFNumber>> = unsafe { CFRetained::from_raw(arr.cast()) };
    spaces_cf
        .iter()
        .filter_map(|num| num.as_i64())
        .filter_map(|value| u64::try_from(value).ok())
        .filter(|value| *value != 0)
        .collect()
}

fn key_focused_window_raw(spaces: &[u64]) -> Option<WindowId> {
    let mut psn = ProcessSerialNumber::default();
    let mut fallback = 0u8;
    if cg_ok(unsafe { SLPSGetKeyFocusProcess(&mut psn, &mut fallback) }).is_err() {
        return None;
    }

    let mut owner = 0;
    if unsafe { SLSGetConnectionIDForPSN(*G_CONNECTION, &psn, &mut owner) } != 0 || owner == 0 {
        return None;
    }

    let filter = WindowQueryFilter {
        owner,
        spaces,
        space_list_options: 0,
        window_list_options: 0x2,
        query_flags: 0x2,
        include_tags: 0,
        exclude_tags: (SLSWindowTags::ON_ALL_WORKSPACES
            | SLSWindowTags::HIDDEN
            | SLSWindowTags::MINIATURIZED)
            .bits(),
    };
    let query = window_query_run(&filter)?;
    let windows: Vec<_> = std::iter::from_fn(|| {
        let window = query.advance()?;
        Some((
            window.window_id(),
            window.parent_id(),
            iterator_window_tags(window.iter),
            window.level(),
            window.pid(),
        ))
    })
    .collect();
    let (id, pid) = key_window_answer(&windows)?;

    Some(WindowId { pid, idx: NonZeroU32::new(id)? })
}

/// The key window among the key-focus process's `windows`, given front to back
/// as (id, parent, tags, level, pid), with the pid of the window it names. The
/// pid is that window's own: the app's menu-bar windows, which the owner query
/// returns too and which are usually in front, report 0.
fn key_window_answer(windows: &[(u32, u32, SLSWindowTags, i32, i32)]) -> Option<(u32, i32)> {
    let id = key_window_in_z_order(
        windows.iter().map(|&(id, parent, tags, level, _)| (id, parent, tags, level)),
    )?;
    let pid = windows.iter().find(|window| window.0 == id).map(|window| window.4);
    Some((id, pid.filter(|&pid| pid > 0)?))
}

/// AppKit orders the key window, or the sheet/popover attached to it, in front of
/// the process's other normal-level windows; never substitute a sibling behind it.
/// Elevated panels, menus and tooltips float regardless of focus.
///
/// A window stands for its parent only when the parent is among `windows`. A
/// context menu has a parent too, a window of the menu's own on no desktop:
/// taken for it, the menu named a window rift has never seen key, and rift had
/// no window focused for as long as the menu was open.
fn key_window_in_z_order(
    windows: impl IntoIterator<Item = (u32, u32, SLSWindowTags, i32)>,
) -> Option<u32> {
    let windows: Vec<_> = windows.into_iter().collect();
    let listed_parent = |parent: u32| {
        (parent != 0 && windows.iter().any(|&(id, ..)| id == parent)).then_some(parent)
    };
    let (id, parent, tags) = windows.iter().find_map(|&(id, parent, tags, level)| {
        let parent = listed_parent(parent);
        (parent.is_some() || level == 0 || tags.contains(SLSWindowTags::DOCUMENT))
            .then_some((id, parent, tags))
    })?;
    parent.or_else(|| tags.contains(SLSWindowTags::DOCUMENT).then_some(id))
}

/// The space on the display currently holding WindowServer focus.
pub fn active_space() -> SpaceId {
    SpaceId::new(trace::observe("active_space", (), || {
        live_answer(|| unsafe { CGSGetActiveSpace(*G_CONNECTION) }, || 0)
    }))
}

#[cfg(test)]
pub fn set_space_window_list_for_connection_override(ids: Option<Vec<u32>>) {
    TEST_SPACE_WINDOW_LIST_OVERRIDE.with(|override_ids| *override_ids.borrow_mut() = ids);
}

#[cfg(test)]
pub fn set_space_window_list_for_space_override(space: u64, ids: Option<Vec<u32>>) {
    TEST_SPACE_WINDOW_LIST_BY_SPACE_OVERRIDE.with(|override_ids| {
        let mut override_ids = override_ids.borrow_mut();
        if let Some(ids) = ids {
            override_ids.insert(space, ids);
        } else {
            override_ids.remove(&space);
        }
    });
}

#[cfg(test)]
pub fn set_window_spaces_override(id: WindowServerId, spaces: Option<Vec<u64>>) {
    TEST_WINDOW_SPACES_OVERRIDE.with(|override_spaces| {
        let mut override_spaces = override_spaces.borrow_mut();
        if let Some(spaces) = spaces {
            override_spaces.insert(id.as_u32(), spaces);
        } else {
            override_spaces.remove(&id.as_u32());
        }
    });
}

#[cfg(test)]
pub fn set_visible_spaces_override(spaces: Option<Vec<u64>>) {
    TEST_VISIBLE_SPACES_OVERRIDE.with(|override_spaces| *override_spaces.borrow_mut() = spaces);
}

#[cfg(test)]
pub fn set_key_focused_window_override(space: SpaceId, window: Option<WindowId>) {
    TEST_KEY_FOCUSED_WINDOW_OVERRIDE.with(|windows| {
        let mut windows = windows.borrow_mut();
        if let Some(window) = window {
            windows.insert(space.get(), window);
        } else {
            windows.remove(&space.get());
        }
    });
}

#[cfg(test)]
pub fn set_window_ordered_in_override(id: WindowServerId, ordered: Option<bool>) {
    TEST_WINDOW_ORDERED_IN_OVERRIDE.with(|override_ordered| {
        let mut override_ordered = override_ordered.borrow_mut();
        if let Some(ordered) = ordered {
            override_ordered.insert(id.as_u32(), ordered);
        } else {
            override_ordered.remove(&id.as_u32());
        }
    });
}

#[cfg(test)]
pub fn set_window_parent_override(id: WindowServerId, parent: Option<WindowServerId>) {
    TEST_WINDOW_PARENT_OVERRIDE.with(|parents| {
        let mut parents = parents.borrow_mut();
        if let Some(parent) = parent {
            parents.insert(id.as_u32(), parent.as_u32());
        } else {
            parents.remove(&id.as_u32());
        }
    });
}

#[cfg(test)]
pub fn set_window_suitability_override(id: WindowServerId, suitable: Option<bool>) {
    TEST_WINDOW_SUITABILITY_OVERRIDE.with(|override_suitable| {
        let mut override_suitable = override_suitable.borrow_mut();
        if let Some(suitable) = suitable {
            override_suitable.insert(id.as_u32(), suitable);
        } else {
            override_suitable.remove(&id.as_u32());
        }
    });
}

pub fn app_window_suitability(id: WindowServerId) -> Option<bool> {
    #[cfg(test)]
    if let Some(suitable) = TEST_WINDOW_SUITABILITY_OVERRIDE
        .with(|override_suitable| override_suitable.borrow().get(&id.as_u32()).copied())
    {
        return Some(suitable);
    }

    trace::observe("app_window_suitability", id.as_u32(), || {
        live_answer(
            || {
                let query = WindowIterator::new(&[id])?;
                if query.count() > 0 && query.advance().is_some() {
                    Some(iterator_window_suitable(query.iter))
                } else {
                    Some(false)
                }
            },
            // What the window server answers for an id it does not know: the
            // question was asked and nothing suitable is there.
            || Some(false),
        )
    })
}

pub fn app_window_suitable(id: WindowServerId) -> bool {
    app_window_suitability(id).unwrap_or(false)
}

pub fn space_is_user(sid: u64) -> bool {
    trace::observe("space_is_user", sid, || {
        // Inert answer: every space a test invents is an ordinary desktop
        // unless the test says otherwise.
        live_answer(|| unsafe { SLSSpaceGetType(*G_CONNECTION, sid) == 0 }, || true)
    })
}
pub fn space_is_fullscreen(sid: u64) -> bool {
    trace::observe("space_is_fullscreen", sid, || {
        // Inert answer: the suite names a fullscreen space by setting the bit
        // the window server itself sets, so a test builds one the same way it
        // builds an ordinary desktop and nothing has to branch on `cfg(test)`.
        live_answer(
            || unsafe { SLSSpaceGetType(*G_CONNECTION, sid) == 4 },
            || sid >= 0x4_0000_0000,
        )
    })
}

// credit: https://github.com/Hammerspoon/hammerspoon/issues/370#issuecomment-545545468
#[cfg_attr(test, allow(unreachable_code))]
pub fn make_key_window(pid: pid_t, wsid: WindowServerId) -> Result<(), CGError> {
    // Never post synthetic focus events at whatever process happens to own an
    // invented pid on the machine running the suite.
    #[cfg(test)]
    {
        let _ = (pid, wsid);
        return Ok(());
    }
    #[allow(non_upper_case_globals)]
    const kCPSUserGenerated: u32 = 0x200;

    let mut event1 = [0u8; 0x100];
    event1[0x04] = 0xf8;
    event1[0x08] = 0x01;
    event1[0x3a] = 0x10;
    event1[0x3c..0x40].copy_from_slice(&wsid.0.to_le_bytes());
    event1[0x20..0x30].fill(0xff);

    let mut event2 = event1;
    event2[0x08] = 0x02;

    let psn = ProcessSerialNumber::for_pid(pid)?;

    unsafe {
        cg_ok(_SLPSSetFrontProcessWithOptions(&psn, wsid.0, kCPSUserGenerated))?;
        cg_ok(SLPSPostEventRecordTo(&psn, event1.as_ptr()))?;
        cg_ok(SLPSPostEventRecordTo(&psn, event2.as_ptr()))?;
    }
    Ok(())
}

pub fn allow_hide_mouse() -> Result<(), CGError> {
    let cid = main_connection();
    let property = CFString::from_str("SetsCursorInBackground");
    let value = CFBoolean::retain(unsafe { kCFBooleanTrue.unwrap_unchecked() });

    cg_ok(unsafe {
        CGSSetConnectionProperty(
            cid,
            cid,
            CFRetained::<CFString>::as_ptr(&property).as_ptr(),
            CFRetained::<CFBoolean>::as_ptr(&value).as_ptr() as *mut CFType,
        )
    })
}

// fast space switching with no animations
// credit: https://gist.github.com/amaanq/6991c7054b6c9816fafa9e29814b1509
#[allow(unsafe_op_in_unsafe_fn)]
#[cfg_attr(test, allow(unreachable_code))]
pub unsafe fn switch_space(
    direction: crate::layout_engine::Direction,
    method: crate::common::config::SpaceSwitchMethod,
) {
    // A test does not get to move the desktop out from under whoever is
    // running it.
    #[cfg(test)]
    {
        let _ = (direction, method);
        return;
    }
    unsafe { crate::sys::space_switch::switch_space(direction, method) };
}

#[cfg(test)]
mod tests {
    use super::{SLSWindowTags, WindowServerId, key_window_answer, key_window_in_z_order};

    #[test]
    fn native_transient_tags_match_observed_appkit_windows() {
        // Captured on this Mac after an AppKit run-loop turn. These are native
        // iterator masks, not fixtures produced by the classifier.
        for (bits, parent, expected) in [
            (0x0000200100482001, 0, false),  // regular and fixed-size NSWindow
            (0x00002001004c6002, 0, true),   // hides-on-deactivate floating NSPanel
            (0x00002001400c2481, 42, true),  // transient NSPopover (also DOCUMENT)
            (0x00002001000ca082, 42, true),  // NSAlert sheet, without MODAL
            (0x0000200100482003, 0, false),  // ordinary floating document
            (0x00002001000ca282, 42, false), // input-transparent attached surface
            (0x0000000080000000, 0, true),   // standalone modal
        ] {
            assert_eq!(
                super::native_window_is_transient(SLSWindowTags::from_bits_retain(bits), parent),
                expected
            );
        }
    }

    #[test]
    fn zero_window_server_id_is_not_a_window_id() {
        assert!(WindowServerId::new(0).as_nonzero().is_none());
        assert_eq!(WindowServerId::new(42).as_nonzero().map(|id| id.get()), Some(42));
    }

    #[test]
    fn key_window_resolves_front_window_without_substituting_a_sibling() {
        let (doc, none) = (SLSWindowTags::DOCUMENT, SLSWindowTags::empty());
        let popup = SLSWindowTags::FLOATING | SLSWindowTags::ATTACHED;
        let cases: [(&[_], _); 5] = [
            (&[(2, 0, doc, 0), (1, 0, doc, 0)], Some(2)),
            // Brave permission bubble attached to 1 while sibling 2 is above 1.
            (&[(3, 1, popup, 0), (2, 0, doc, 0), (1, 0, doc, 0)], Some(1)),
            (&[(3, 0, none, 3), (1, 0, doc, 0)], Some(1)),
            (&[(3, 0, popup, 0), (2, 0, doc, 0)], None),
            (&[(3, 0, none, 101)], None),
        ];
        for (windows, expected) in cases {
            assert_eq!(
                key_window_in_z_order(windows.iter().copied()),
                expected,
                "{windows:?}"
            );
        }
    }

    #[test]
    fn key_window_passes_over_a_context_menu_attached_to_no_listed_window() {
        let tags = SLSWindowTags::from_bits_retain;
        // Captured in the guest (macOS 27.2) with a context menu open on a
        // TextEdit document, front to back as the focus resolver queries the
        // key-focus process: the menu, whose parent the query does not return
        // because it is on no desktop; the app's menu-bar windows; the
        // document, which AX still reports focused; two strips along the top
        // of each display, below everything.
        let menu = [
            (42979, 42978, tags(0x00000001400d2082), 101),
            (42926, 0, tags(0x008140000d000400), 24),
            (12949, 0, tags(0x008140000d000400), 24),
            (42975, 0, tags(0x0300000100482001), 0),
            (42927, 0, tags(0x0085004000011208), -2147483602),
            (42921, 0, tags(0x0085004000011208), -2147483602),
        ];
        assert_eq!(key_window_in_z_order(menu), Some(42975));

        // Attached to a window the query did return, an elevated window still
        // stands for it, behind a sibling or not.
        let doc = SLSWindowTags::DOCUMENT;
        let popover = SLSWindowTags::FLOATING | SLSWindowTags::ATTACHED;
        assert_eq!(
            key_window_in_z_order([(3, 1, popover, 101), (2, 0, doc, 0), (1, 0, doc, 0)]),
            Some(1)
        );
    }

    #[test]
    fn key_window_answer_takes_the_pid_of_the_window_it_names() {
        let tags = SLSWindowTags::from_bits_retain;
        // The same capture, menu closed, with the pids the iterator reported:
        // the app's menu-bar windows, in front of the document, report 0.
        let desktop = [
            (42926, 0, tags(0x008140000d000400), 24, 0),
            (12949, 0, tags(0x008140000d000400), 24, 0),
            (42975, 0, tags(0x0300000100482001), 0, 11791),
            (42927, 0, tags(0x0085004000011208), -2147483602, 0),
        ];
        assert_eq!(key_window_answer(&desktop), Some((42975, 11791)));

        // A window that reports no process is no answer, not even as the
        // parent of the window in front.
        let popover = SLSWindowTags::FLOATING | SLSWindowTags::ATTACHED;
        assert_eq!(
            key_window_answer(&[(3, 42926, popover, 101, 11791), desktop[0]]),
            None
        );
    }
}

#[cfg(test)]
pub fn window_space_query_count() -> usize {
    TEST_WINDOW_SPACE_QUERY_COUNT.with(|count| count.get())
}

#[cfg(test)]
pub fn window_order_query_count() -> usize {
    TEST_WINDOW_ORDER_QUERY_COUNT.with(|count| count.get())
}

#[cfg(test)]
pub fn set_space_membership_query_failed(space: u64, failed: bool) {
    TEST_FAILED_SPACE_QUERIES.with(|spaces| {
        if failed {
            spaces.borrow_mut().insert(space);
        } else {
            spaces.borrow_mut().remove(&space);
        }
    });
}
