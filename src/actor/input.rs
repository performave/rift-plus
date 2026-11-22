//! Keyboard, mouse and native gesture arbitration on one HID input thread.

use std::cell::{Cell, RefCell};
use std::panic::AssertUnwindSafe;
use std::str::FromStr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicI32, Ordering};
use std::time::Duration;

use objc2_app_kit::{NSEvent, NSEventType, NSWorkspace};
use objc2_core_foundation::{CGPoint, CGRect};
use objc2_core_graphics::{
    CGDisplayBounds, CGEvent, CGEventField, CGEventFlags, CGEventMask, CGEventSource,
    CGEventSourceStateID, CGEventTapLocation as CGTapLoc, CGEventTapOptions as CGTapOpt,
    CGEventTapProxy, CGEventType,
};
use tracing::{debug, error, info, trace, warn};

use super::reactor::{self, Event};
use crate::actor;
use crate::actor::spaces::ForwardedSpaceState;
use crate::actor::wm_controller::{self, WmCommand, WmEvent};
use crate::common::collections::{HashMap, HashSet};
use crate::common::config::{
    BindingModeSpecs, Config, DragDropSettings, HorizontalMouseWarp, MissionControlSettings,
    MouseAction, MouseDragAction, MouseDragButton, MouseModifier, MouseSettings, OverviewCommand,
};
use crate::sys::event::{self, Hotkey, KeyCode};
use crate::sys::hotkey::{
    Modifiers, is_modifier_key, key_code_from_event, modifier_key_is_active, modifiers_from_flags,
    modifiers_from_flags_with_keys,
};
use crate::sys::screen::{CoordinateConverter, SpaceId};
use crate::sys::timer::Timer;
use crate::sys::window_server::WindowServerId;
use crate::sys::{gesture, power, window_server};

const MOUSE_MOVE_MIN_INTERVAL_NS_NORMAL: u64 = 16_000_000; // 16ms ~= 62 Hz
const MOUSE_MOVE_MIN_INTERVAL_NS_LOW_POWER: u64 = 32_000_000; // 32ms ~= 31 Hz

/// Both buttons' presses and releases (`LeftMouseDown`, `LeftMouseUp`,
/// `RightMouseDown`, `RightMouseUp`): what the tap feeds the button state from.
const BUTTON_MASK: CGEventMask = 0x1E;
/// `LeftMouseDragged` and `RightMouseDragged`, which the fork's gestures are
/// driven by (DR-24).
const DRAG_MASK: CGEventMask = 0xC0;

/// Minimum gap between the wakes a captured drag sends the reactor (DR-22).
///
/// The tap sees drag events at the pointer's full report rate, and each
/// update lays out the workspace. yabai's 68ms was slow enough for the
/// reactor to keep up, at the cost of a visibly stepped 15Hz gesture. The
/// publisher keeps only the newest position and never queues a second wake,
/// so an update the reactor cannot keep up with is replaced rather than
/// queued and the gesture clocks itself; what is left to limit is how often
/// the reactor is asked to arrange. No movement is lost in between: every
/// sample is a position measured against the press, and the newest one is
/// always the one handled.
const MODIFIER_DRAG_INTERVAL: Duration = Duration::from_millis(8);

/// How far a press on a float's grab strip has to travel before rift takes
/// the drag over from the app (DR-13); short of it, it is a click.
const TAKEOVER_THRESHOLD: f64 = 12.0;

/// The strip along a float's top that counts as its grab strip (title or tab
/// bar), for the takeover.
pub(crate) const FLOAT_STRIP_HEIGHT: f64 = 44.0;

#[derive(Debug)]
pub enum Request {
    Warp(CGPoint),
    /// Carry the cursor's position within `from` to the same spot in `to`.
    WarpRelative {
        from: Option<CGRect>,
        to: CGRect,
    },
    HideOnFocus,
    EnforceHidden,
    SpaceStateUpdated(ForwardedSpaceState, CoordinateConverter),
    SetEventProcessing(bool),
    SetFocusFollowsMouseEnabled(bool),
    EnableHotkeys,
    SetBindingMode(String),
    KeyboardLayoutChanged(MissionControlSettings),
    ConfigUpdated(Config),
    /// Complete gesture routes for visible spaces with Rift management enabled.
    LayoutModesChanged(Vec<(SpaceId, crate::common::config::LayoutMode)>),
    SetLowPowerMode(bool),
    SetMissionControlActive(bool, Vec<CGRect>),
    ReleaseMissionControl,
    /// The grab strips (title or tab bars) of the floating windows, for the
    /// plain-drag takeover (DR-13): `(window server id, pid, strip)`.
    SetFloatDragStrips(Vec<(u32, i32, CGRect)>),
    /// Where the tiled windows are, for the edge-resize hit test (DR-23):
    /// `(window server id, pid, frame)`.
    SetTileFrames(Vec<(u32, i32, CGRect)>),
}

// The IPC acknowledgement is sent only after this store. The input tap therefore
// sees the lease before Settings starts accepting a recorded key. Only foreground
// keys bypass bindings; a crashed or background recorder cannot disable hotkeys.
static SHORTCUT_RECORDER: AtomicI32 = AtomicI32::new(0);

pub(crate) fn set_shortcut_recording(pid: i32, recording: bool) {
    if recording && pid > 0 {
        SHORTCUT_RECORDER.store(pid, Ordering::Release);
    } else {
        let _ = SHORTCUT_RECORDER.compare_exchange(pid, 0, Ordering::AcqRel, Ordering::Acquire);
    }
}

fn shortcut_recorder_is_frontmost() -> bool {
    let pid = SHORTCUT_RECORDER.load(Ordering::Acquire);
    pid > 0
        && NSWorkspace::sharedWorkspace()
            .frontmostApplication()
            .is_some_and(|app| app.processIdentifier() == pid)
}

#[derive(Clone, Copy)]
struct OverviewHotkey {
    trigger: Option<KeyCode>,
    flags: CGEventFlags,
}

pub struct Input {
    events_tx: reactor::Sender,
    requests_rx: Option<Receiver>,
    state: RefCell<State>,
    event_mask: Cell<CGEventMask>,
    mission_control_active: Cell<bool>,
    activate_on_hotkey_release: Cell<bool>,
    overview_hotkey: Cell<Option<OverviewHotkey>>,
    overview_keys: RefCell<HashMap<Hotkey, OverviewCommand>>,
    mission_control_bounds: RefCell<Vec<CGRect>>,
    overview_buttons: Cell<u8>,
    mouse_move_last_timestamp: Cell<Option<u64>>,
    mouse_move_min_interval_ticks: Cell<u64>,
    mouse_location: Cell<CGPoint>,
    horizontal_mouse_warp: Cell<Option<HorizontalMouseWarp>>,
    warp_screens: RefCell<Vec<CGRect>>,
    mouse_focus_publisher: reactor::MouseFocusPublisher,
    drag_motion_publisher: crate::actor::drag::DragMotionPublisher,
    /// When a captured drag last woke the reactor (`MODIFIER_DRAG_INTERVAL`).
    captured_motion_woke: Cell<Option<std::time::Instant>>,
    /// See `Request::SetFloatDragStrips`.
    float_strips: RefCell<Vec<(u32, i32, CGRect)>>,
    /// See `Request::SetTileFrames`.
    tile_frames: RefCell<Vec<(u32, i32, CGRect)>>,
    /// A press that landed on a float's grab strip: `(down point, window
    /// server id, pid)`. It becomes a takeover once the pointer has moved
    /// past `TAKEOVER_THRESHOLD`, and is forgotten at the release (a click).
    pending_float_grab: Cell<Option<(CGPoint, u32, i32)>>,
    native_motion_active: Arc<AtomicBool>,
    gesture_control: super::gesture::Control,
    gesture_filter: RefCell<gesture::Filter>,
    tap: RefCell<Option<crate::sys::event_tap::EventTap>>,
    tap_generation: Cell<u64>,
    disable_hotkey: RefCell<Option<Hotkey>>,
    binding_mode_specs: RefCell<BindingModeSpecs>,
    hotkeys: RefCell<Vec<HashMap<Hotkey, Vec<WmCommand>>>>,
    mode_indices: RefCell<HashMap<String, usize>>,
    active_mode: Cell<usize>,
    hotkeys_active: Cell<bool>,
    wm_sender: wm_controller::Sender,
    mission_control_tx: RefCell<Option<super::mission_control::Sender>>,
}

impl Drop for Input {
    fn drop(&mut self) {
        // Unregister callbacks before their state is destroyed.
        self.gesture_control.stop(&self.events_tx);
        self.tap.get_mut().take();
    }
}

struct State {
    hide_count: u32,
    mouse_hides_on_focus: bool,
    focus_follows_mouse_config_enabled: bool,
    converter: CoordinateConverter,
    screens: Vec<CGRect>,
    event_processing_enabled: bool,
    focus_follows_mouse_enabled: bool,
    disable_hotkey_active: bool,
    low_power_mode: bool,
    pressed_keys: HashSet<KeyCode>,
    current_flags: CGEventFlags,
    screen_spaces: Vec<(CGRect, SpaceId)>,
    layout_mode_by_space: HashMap<SpaceId, crate::common::config::LayoutMode>,
    mouse_features_enabled: bool,
    mouse_settings: DragDropSettings,
    /// The fork's `[settings.mouse]`: modifier drags matched exactly, move or
    /// resize on either button, the tile-edge grab and the float-strip
    /// takeover (decision 8).
    mouse: MouseSettings,
    captured_button: Option<crate::actor::drag::MouseButton>,
    gesture_settings: super::gesture::Settings,
}

impl Default for State {
    fn default() -> Self {
        Self {
            hide_count: 0,
            mouse_hides_on_focus: false,
            focus_follows_mouse_config_enabled: false,
            converter: CoordinateConverter::default(),
            screens: Vec::new(),
            event_processing_enabled: false,
            focus_follows_mouse_enabled: true,
            disable_hotkey_active: false,
            low_power_mode: power::is_low_power_mode_enabled(),
            pressed_keys: HashSet::with_capacity_and_hasher(256, Default::default()),
            current_flags: CGEventFlags::empty(),
            screen_spaces: Vec::new(),
            layout_mode_by_space: HashMap::default(),
            mouse_features_enabled: false,
            mouse_settings: DragDropSettings::default(),
            mouse: MouseSettings::default(),
            captured_button: None,
            gesture_settings: super::gesture::Settings::new(&Config::default()),
        }
    }
}

pub type Sender = actor::Sender<Request>;
pub type Receiver = actor::Receiver<Request>;

struct CallbackCtx {
    // Input owns the tap; the callback cannot outlive it or leave its thread.
    this: *const Input,
    recovery_tx: tokio::sync::mpsc::UnboundedSender<Recovery>,
    tap_generation: u64,
}

#[derive(Clone, Copy, Debug)]
enum Recovery {
    TapInvalidated(u64),
    NativeGestureHeld,
}

unsafe fn drop_input_ctx(ptr: *mut std::ffi::c_void) {
    unsafe { drop(Box::from_raw(ptr as *mut CallbackCtx)) };
}

impl Input {
    fn desired_event_mask(&self) -> CGEventMask {
        let state = self.state.borrow();
        let disable_hotkey = self.disable_hotkey.borrow();
        let keyed_disable =
            disable_hotkey.as_ref().is_some_and(|key| !is_modifier_key(key.key_code));
        let hotkeys_enabled = self.hotkeys.borrow().iter().any(|map| !map.is_empty());
        let mut mask = build_event_mask(
            // Keyboard launchers must end wake/unlock activation suppression
            // even when no Rift keyboard bindings are configured.
            true,
            hotkeys_enabled || disable_hotkey.is_some(),
            (state.event_processing_enabled
                && (state.mouse_hides_on_focus
                    || self.horizontal_mouse_warp.get().is_some()
                    || (state.focus_follows_mouse_config_enabled
                        && state.focus_follows_mouse_enabled)))
                || self.mission_control_active.get(),
            state.event_processing_enabled && state.mouse_hides_on_focus,
            keyed_disable || (self.activate_on_hotkey_release.get() && hotkeys_enabled),
        );
        // AX can acquire a drag before optional input processing is enabled.
        if state.mouse_features_enabled {
            mask |= 1u64 << CGEventType::LeftMouseDragged.0;
        }
        // The tap is what keeps the button state the reactor and every app
        // actor read (`event::get_mouse_state`), which button a click came up
        // with (FO-11) and whether a key followed it (IN-03), so it sees every
        // press and release of both buttons whatever else is configured.
        mask |= BUTTON_MASK;
        // And the drags in between whenever it handles the mouse at all: the
        // fork drives modifier drags, the tile-edge grab and the float-strip
        // takeover from the tap itself (DR-24). Upstream asks for drags only
        // for its own drag features, because it acquires drags through AX, and
        // taking its mask once left every one of these gestures dead -- the
        // press captured with nothing to continue it -- while every test
        // passed.
        if state.event_processing_enabled {
            mask |= DRAG_MASK;
        }
        if self.mission_control_active.get() {
            mask |= (1u64 << CGEventType::LeftMouseDown.0)
                | (1u64 << CGEventType::LeftMouseUp.0)
                | (1u64 << CGEventType::LeftMouseDragged.0)
                | (1u64 << CGEventType::RightMouseDown.0)
                | (1u64 << CGEventType::RightMouseDragged.0)
                | (1u64 << CGEventType::RightMouseUp.0)
                | (1u64 << CGEventType::ScrollWheel.0);
        }
        if state.event_processing_enabled && state.mouse_features_enabled {
            if state.mouse_settings.action1 != MouseAction::None {
                mask |= 1u64 << CGEventType::LeftMouseDown.0;
            }
            if state.mouse_settings.action2 != MouseAction::None {
                mask |= (1u64 << CGEventType::RightMouseDown.0)
                    | (1u64 << CGEventType::RightMouseDragged.0);
            }
        }
        if state.event_processing_enabled && self.horizontal_mouse_warp.get().is_some() {
            mask |= (1u64 << CGEventType::LeftMouseDragged.0)
                | (1u64 << CGEventType::RightMouseDragged.0);
        }
        if state.gesture_settings.enabled() || self.mission_control_active.get() {
            mask |= gesture::EVENT_MASK;
        }
        mask
    }

    fn create_tap_with_mask(
        &self,
        mask: CGEventMask,
        recovery_tx: tokio::sync::mpsc::UnboundedSender<Recovery>,
    ) -> Option<crate::sys::event_tap::EventTap> {
        let tap_generation = self.tap_generation.get().wrapping_add(1);
        let ctx = Box::new(CallbackCtx {
            this: self as *const Input,
            recovery_tx,
            tap_generation,
        });
        let ctx_ptr = Box::into_raw(ctx) as *mut std::ffi::c_void;

        let tap = unsafe {
            crate::sys::event_tap::EventTap::new(
                CGTapLoc::HIDEventTap,
                CGTapOpt::Default,
                mask,
                Some(input_callback),
                ctx_ptr,
                Some(drop_input_ctx),
                Some(event_tap_reenabled),
                Some(event_tap_invalidated),
            )
        };

        if tap.is_none() {
            unsafe { drop(Box::from_raw(ctx_ptr as *mut CallbackCtx)) };
        }

        if tap.is_some() {
            self.tap_generation.set(tap_generation);
        }
        tap
    }

    fn rebuild_event_tap_mask_if_needed(
        &self,
        recovery_tx: &tokio::sync::mpsc::UnboundedSender<Recovery>,
    ) {
        let next_mask = self.desired_event_mask();
        if next_mask == self.event_mask.get() && (next_mask == 0 || self.tap.borrow().is_some()) {
            return;
        }

        self.reset_gestures();
        self.tap.borrow_mut().take();
        if next_mask == 0 {
            self.event_mask.set(0);
            return;
        }
        let Some(new_tap) = self.create_tap_with_mask(next_mask, recovery_tx.clone()) else {
            warn!("Failed to rebuild event tap with updated mask");
            return;
        };

        *self.tap.borrow_mut() = Some(new_tap);
        self.event_mask.set(next_mask);
    }

    fn rebuild_invalidated_event_tap(
        &self,
        generation: u64,
        recovery_tx: &tokio::sync::mpsc::UnboundedSender<Recovery>,
    ) {
        if generation != self.tap_generation.get() {
            debug!(generation, "Ignoring invalidation from a replaced event tap");
            return;
        }

        self.tap.borrow_mut().take();
        self.reconcile_after_tap_reenabled();
        self.rebuild_event_tap_mask_if_needed(recovery_tx);
    }

    pub fn new(
        config: Config,
        events_tx: reactor::Sender,
        requests_rx: Receiver,
        wm_sender: wm_controller::Sender,
        mission_control_tx: Option<super::mission_control::Sender>,
        native_motion_active: Arc<AtomicBool>,
    ) -> Self {
        let disable_hotkey = config
            .settings
            .focus_follows_mouse_disable_hotkey
            .clone()
            .and_then(|spec| spec.to_hotkey());
        let mut state = State::default();
        state.mouse_hides_on_focus = config.settings.mouse_hides_on_focus;
        state.focus_follows_mouse_config_enabled = config.settings.focus_follows_mouse;
        state.mouse_features_enabled = config.settings.drag_drop.enabled;
        state.mouse_settings = config.settings.drag_drop;
        state.mouse = config.settings.mouse;
        state.disable_hotkey_active = disable_hotkey
            .as_ref()
            .map(|target| state.compute_disable_hotkey_active(target))
            .unwrap_or(false);
        state.gesture_settings = super::gesture::Settings::new(&config);
        let gesture_control = super::gesture::Control::new(&config);
        let mouse_move_min_interval_ticks = mouse_move_sampling_profile(state.low_power_mode);
        let input = Input {
            events_tx,
            requests_rx: Some(requests_rx),
            state: RefCell::new(state),
            event_mask: Cell::new(0),
            mission_control_active: Cell::new(false),
            activate_on_hotkey_release: Cell::new(
                config.settings.ui.mission_control.activate_on_hotkey_release,
            ),
            overview_hotkey: Cell::new(None),
            overview_keys: RefCell::default(),
            mission_control_bounds: RefCell::new(Vec::new()),
            overview_buttons: Cell::new(0),
            mouse_move_last_timestamp: Cell::new(None),
            mouse_move_min_interval_ticks: Cell::new(mouse_move_min_interval_ticks),
            mouse_location: Cell::new(CGPoint::new(0.0, 0.0)),
            horizontal_mouse_warp: Cell::new(config.settings.horizontal_mouse_warp),
            warp_screens: RefCell::new(Vec::new()),
            mouse_focus_publisher: reactor::MouseFocusPublisher::default(),
            drag_motion_publisher: crate::actor::drag::DragMotionPublisher::default(),
            captured_motion_woke: Cell::new(None),
            float_strips: RefCell::new(Vec::new()),
            tile_frames: RefCell::new(Vec::new()),
            pending_float_grab: Cell::new(None),
            native_motion_active,
            gesture_control,
            gesture_filter: RefCell::new(gesture::Filter::default()),
            tap: RefCell::new(None),
            tap_generation: Cell::new(0),
            disable_hotkey: RefCell::new(disable_hotkey),
            binding_mode_specs: RefCell::new(Vec::new()),
            hotkeys: RefCell::new(Vec::new()),
            mode_indices: RefCell::new(HashMap::default()),
            active_mode: Cell::new(0),
            hotkeys_active: Cell::new(false),
            wm_sender,
            mission_control_tx: RefCell::new(mission_control_tx),
        };
        input.install_binding_specs(config.binding_mode_specs);
        input.rebuild_overview_keys(&config.settings.ui.mission_control);
        input
    }

    pub async fn run(mut self) {
        let mut requests_rx = self.requests_rx.take().unwrap();
        let (recovery_tx, mut recovery_rx) = tokio::sync::mpsc::unbounded_channel();

        let this = Box::new(self);

        this.rebuild_event_tap_mask_if_needed(&recovery_tx);
        let _gesture_monitor = this.gesture_control.start(this.events_tx.clone());

        if this.state.borrow().mouse_hides_on_focus {
            if let Err(e) = window_server::allow_hide_mouse() {
                error!(
                    "Could not enable mouse hiding: {e:?}. \
                    mouse_hides_on_focus will have no effect."
                );
            }
        }

        // One reusable hold timer, rearmed only when the deadline changes.
        let mut hold_timer = Timer::manual();
        let mut armed = None;
        loop {
            let hold_deadline = this.gesture_filter.borrow().hold_deadline();
            if hold_deadline != armed {
                armed = hold_deadline;
                hold_timer.set_next_fire(hold_deadline.map_or(Duration::MAX, |d| {
                    d.saturating_duration_since(std::time::Instant::now())
                }));
            }
            tokio::select! {
                Some(()) = hold_timer.next(), if armed.is_some() => {
                    // Fires once per arm; rearm next turn even if the deadline is unchanged.
                    armed = None;
                    let owner = this.gesture_control.ownership_guard();
                    this.gesture_filter.borrow_mut().release_expired(*owner);
                }

                // select evaluates disabled futures too; defer timer creation
                // so healthy taps allocate no timer and schedule no wakeup.
                _ = async { Timer::sleep(Duration::from_secs(1)).with_tolerance(Duration::from_millis(100)).await },
                    if this.tap.borrow().is_none() && this.desired_event_mask() != 0 => {
                    this.rebuild_event_tap_mask_if_needed(&recovery_tx);
                    if this.tap.borrow().is_some() { this.reconcile_after_tap_reenabled(); }
                }
                maybe_recovery = recovery_rx.recv() => {
                    let Some(recovery) = maybe_recovery else { break };
                    match recovery {
                        Recovery::NativeGestureHeld => {}
                        Recovery::TapInvalidated(generation) => {
                            this.rebuild_invalidated_event_tap(generation, &recovery_tx);
                        }
                    }
                }
                maybe_request = requests_rx.recv() => {
                    let Some((span, request)) = maybe_request else { break };
                    let _guard = span.enter();
                    this.on_request(request, &recovery_tx);
                }
            }
        }
    }

    fn on_request(
        &self,
        request: Request,
        recovery_tx: &tokio::sync::mpsc::UnboundedSender<Recovery>,
    ) {
        let reset_gestures = match &request {
            Request::SpaceStateUpdated(snapshot, _) => !snapshot
                .screens
                .iter()
                .filter_map(|s| s.space.map(|space| (s.frame, space)))
                .eq(self.state.borrow().screen_spaces.iter().copied()),
            Request::LayoutModesChanged(modes) => {
                let state = self.state.borrow();
                modes.len() != state.layout_mode_by_space.len()
                    || modes
                        .iter()
                        .any(|(space, mode)| state.layout_mode_by_space.get(space) != Some(mode))
            }
            Request::SetEventProcessing(enabled) => {
                *enabled != self.state.borrow().event_processing_enabled
            }
            Request::SetMissionControlActive(active, _) => {
                *active != self.mission_control_active.get()
            }
            Request::ConfigUpdated(_) | Request::ReleaseMissionControl => true,
            _ => false,
        };
        if reset_gestures {
            self.reset_gestures();
        }
        let configure_gestures =
            reset_gestures || matches!(&request, Request::SpaceStateUpdated(..));
        let mut should_rebuild_mask = false;
        let mut state = self.state.borrow_mut();
        match request {
            Request::ReleaseMissionControl => {
                self.overview_hotkey.set(None);
                self.mission_control_tx.borrow_mut().take();
                self.mission_control_active.set(false);
                self.mission_control_bounds.borrow_mut().clear();
                self.overview_buttons.set(0);
                should_rebuild_mask = true;
            }
            Request::SetMissionControlActive(active, bounds) => {
                if *self.mission_control_bounds.borrow() != bounds {
                    self.overview_buttons.set(0);
                }
                *self.mission_control_bounds.borrow_mut() = bounds;
                if !active {
                    self.overview_buttons.set(0);
                }
                self.mission_control_active.set(active);
                if active {
                    // Key releases can precede this asynchronous open acknowledgement.
                    self.finish_overview_hotkey();
                } else {
                    self.overview_hotkey.set(None);
                }
                self.reset_mouse_move_sample_gate();
                if active && state.hide_count > 0 {
                    state.show_mouse();
                }
                should_rebuild_mask = true;
            }
            Request::Warp(_) | Request::WarpRelative { .. } => {
                let point = match request {
                    Request::WarpRelative { from, to } => {
                        relative_point(event::current_cursor_location().ok(), from, to)
                    }
                    Request::Warp(point) => point,
                    _ => unreachable!(),
                };
                crate::sys::trace::act("warp", &(point.x, point.y));
                if let Err(e) = event::warp_mouse(point) {
                    warn!("Failed to warp mouse: {e:?}");
                }
                if state.mouse_hides_on_focus && state.hide_count == 0 {
                    debug!("Hiding mouse");
                    state.hide_mouse();
                }
            }
            Request::HideOnFocus => {
                if state.mouse_hides_on_focus && state.hide_count == 0 {
                    debug!("Hiding mouse after window focus changed");
                    state.hide_mouse();
                }
            }
            Request::EnforceHidden => {
                if state.hide_count > 0 {
                    state.hide_mouse();
                }
            }
            Request::SpaceStateUpdated(space_state, converter) => {
                state.screens = space_state.screens.iter().map(|screen| screen.frame).collect();
                // ScreenInfo.frame excludes menu bar/Dock areas; cursor edges use raw CG bounds.
                let mut screens = self.warp_screens.borrow_mut();
                *screens = space_state
                    .screens
                    .iter()
                    .map(|screen| CGDisplayBounds(screen.id.as_u32()))
                    .collect();
                sort_warp_screens(&mut screens, self.horizontal_mouse_warp.get());
                state.screen_spaces = space_state
                    .screens
                    .into_iter()
                    .filter_map(|screen| screen.space.map(|space| (screen.frame, space)))
                    .collect();
                state.converter = converter;
            }
            Request::SetEventProcessing(enabled) => {
                self.pending_float_grab.set(None);
                if state.captured_button.take().is_some() {
                    self.events_tx.send(Event::DragCancel);
                }
                state.event_processing_enabled = enabled;
                if enabled {
                    self.reset_mouse_move_sample_gate();
                }
                should_rebuild_mask = true;
            }
            Request::SetFocusFollowsMouseEnabled(enabled) => {
                debug!(
                    "focus_follows_mouse temporarily {}",
                    if enabled { "enabled" } else { "disabled" }
                );
                state.focus_follows_mouse_enabled = enabled;
                if enabled {
                    self.reset_mouse_move_sample_gate();
                }
                should_rebuild_mask = true;
            }
            Request::EnableHotkeys => {
                if !self.hotkeys_active.replace(true) {
                    self.rebuild_binding_maps();
                    should_rebuild_mask = true;
                }
            }
            Request::SetBindingMode(target) => self.transition_binding_mode(&target),
            Request::KeyboardLayoutChanged(overview) => {
                self.rebuild_overview_keys(&overview);
                if self.hotkeys_active.get() {
                    self.rebuild_binding_maps();
                    should_rebuild_mask = true;
                }
            }
            Request::ConfigUpdated(new_config) => {
                self.rebuild_overview_keys(&new_config.settings.ui.mission_control);
                self.activate_on_hotkey_release
                    .set(new_config.settings.ui.mission_control.activate_on_hotkey_release);
                self.overview_hotkey.set(None);
                if *self.binding_mode_specs.borrow() != new_config.binding_mode_specs {
                    self.install_binding_specs(new_config.binding_mode_specs.clone());
                }
                let cancel_captured_drag = state.captured_button.is_some()
                    && (!new_config.settings.drag_drop.enabled
                        || new_config.settings.drag_drop != state.mouse_settings
                        || new_config.settings.mouse != state.mouse);
                self.pending_float_grab.set(None);
                if cancel_captured_drag {
                    state.captured_button = None;
                    self.events_tx.send(Event::DragCancel);
                }
                state.gesture_settings = super::gesture::Settings::new(&new_config);
                let mouse_hides_on_focus = new_config.settings.mouse_hides_on_focus;
                let focus_follows_mouse_config_enabled = new_config.settings.focus_follows_mouse;
                let mouse_features_enabled = new_config.settings.drag_drop.enabled;
                let disable_hotkey = new_config
                    .settings
                    .focus_follows_mouse_disable_hotkey
                    .clone()
                    .and_then(|spec| spec.to_hotkey());
                *self.disable_hotkey.borrow_mut() = disable_hotkey;
                {
                    let prev_mouse_hides_on_focus = state.mouse_hides_on_focus;
                    let prev_focus_follows_mouse_config_enabled =
                        state.focus_follows_mouse_config_enabled;
                    state.mouse_hides_on_focus = mouse_hides_on_focus;
                    state.focus_follows_mouse_config_enabled = focus_follows_mouse_config_enabled;
                    let direction = new_config.settings.horizontal_mouse_warp;
                    if self.horizontal_mouse_warp.replace(direction) != direction {
                        sort_warp_screens(&mut self.warp_screens.borrow_mut(), direction);
                    }
                    state.mouse_features_enabled = mouse_features_enabled;
                    state.mouse_settings = new_config.settings.drag_drop;
                    state.mouse = new_config.settings.mouse;
                    let prev_active = state.disable_hotkey_active;
                    state.disable_hotkey_active = self
                        .disable_hotkey
                        .borrow()
                        .as_ref()
                        .map(|target| state.compute_disable_hotkey_active(target))
                        .unwrap_or(false);
                    if prev_active && !state.disable_hotkey_active {
                        self.reset_mouse_move_sample_gate();
                    }
                    if prev_focus_follows_mouse_config_enabled
                        != state.focus_follows_mouse_config_enabled
                    {
                        self.reset_mouse_move_sample_gate();
                    }
                    if prev_mouse_hides_on_focus
                        && !state.mouse_hides_on_focus
                        && state.hide_count > 0
                    {
                        debug!("Showing mouse after disabling mouse_hides_on_focus");
                        state.show_mouse();
                    }
                }
                should_rebuild_mask = true;
            }
            Request::SetFloatDragStrips(strips) => *self.float_strips.borrow_mut() = strips,
            Request::SetTileFrames(frames) => *self.tile_frames.borrow_mut() = frames,
            Request::LayoutModesChanged(modes) => {
                state.layout_mode_by_space.clear();
                for (space, mode) in modes {
                    state.layout_mode_by_space.insert(space, mode);
                }
                debug!(
                    "Updated layout modes for {} spaces",
                    state.layout_mode_by_space.len()
                );
            }
            Request::SetLowPowerMode(enabled) => {
                if state.low_power_mode != enabled {
                    debug!("low_power_mode changed in event tap: {}", enabled);
                    state.low_power_mode = enabled;
                    self.mouse_move_min_interval_ticks.set(mouse_move_sampling_profile(enabled));
                    self.reset_mouse_move_sample_gate();
                }
            }
        }
        if configure_gestures {
            self.gesture_control.configure(
                state.gesture_settings,
                state.event_processing_enabled && !self.mission_control_active.get(),
                state
                    .screen_spaces
                    .iter()
                    .filter_map(|&(frame, space)| {
                        // Missing routes are disabled or not ready, rather than
                        // candidates for the configured default layout.
                        let mode = state.layout_mode_by_space.get(&space).copied()?;
                        Some((frame, space, mode))
                    })
                    .collect(),
            );
        }
        drop(state);

        if should_rebuild_mask {
            self.rebuild_event_tap_mask_if_needed(recovery_tx);
        }
    }

    fn refresh_disable_hotkey_state(&self, state: &mut State) {
        let Some(target) = self.disable_hotkey.borrow().as_ref().cloned() else {
            return;
        };
        let prev_active = state.disable_hotkey_active;
        state.disable_hotkey_active = state.compute_disable_hotkey_active(&target);
        if state.disable_hotkey_active != prev_active {
            if !state.disable_hotkey_active {
                self.reset_mouse_move_sample_gate();
            }
        }
    }

    #[inline]
    fn reset_mouse_move_sample_gate(&self) { self.mouse_move_last_timestamp.set(None); }

    fn reconcile_after_tap_reenabled(&self) {
        // A release may have been lost; do not activate from a later unrelated event.
        self.overview_hotkey.set(None);
        // And the button state the tap keeps with it, which would otherwise
        // say a button is down until the next click.
        event::resync_mouse_state();
        let mut state = self.state.borrow_mut();
        self.reset_gestures();
        state.captured_button = None;
        self.pending_float_grab.set(None);
        self.events_tx.send(Event::DragCancel);
        let flags = CGEventSource::flags_state(CGEventSourceStateID::HIDSystemState);
        debug!(?flags, "Event tap was re-enabled; reconciling pressed keys");
        state.reconcile_after_event_tap_reenabled(flags);
        drop(state);
        self.refresh_disable_hotkey_state(&mut self.state.borrow_mut());
    }

    fn overview_contains(&self, point: CGPoint) -> bool {
        self.mission_control_bounds.borrow().iter().any(|r| {
            point.x >= r.min().x
                && point.y >= r.min().y
                && point.x < r.max().x
                && point.y < r.max().y
        })
    }

    fn on_event(
        &self,
        event_type: CGEventType,
        event: &CGEvent,
        proxy: Option<CGEventTapProxy>,
    ) -> bool {
        if mouse_button_of(event_type).is_some() {
            // A mouse event rift posted itself (the release that closes a
            // click under a float-strip takeover) passes through untouched:
            // read as the user's, it would flip the button state while the
            // physical button is still down.
            if event::is_rift_synthetic_event(event) {
                return true;
            }
            // Before anything can consume the event, the overview included.
            note_button_state(event_type);
        }
        if self.mission_control_active.get()
            && matches!(
                event_type,
                CGEventType::LeftMouseDown
                    | CGEventType::LeftMouseUp
                    | CGEventType::LeftMouseDragged
                    | CGEventType::RightMouseDown
                    | CGEventType::RightMouseUp
                    | CGEventType::RightMouseDragged
                    | CGEventType::MouseMoved
                    | CGEventType::ScrollWheel
            )
        {
            let point = CGEvent::location(Some(event));
            let inside = self.overview_contains(point);
            let (down, up) = match event_type {
                CGEventType::LeftMouseDown => (1, 0),
                CGEventType::RightMouseDown => (2, 0),
                CGEventType::LeftMouseUp => (0, 1),
                CGEventType::RightMouseUp => (0, 2),
                _ => (0, 0),
            };
            let captured = self.overview_buttons.get() != 0
                && matches!(
                    event_type,
                    CGEventType::LeftMouseDragged
                        | CGEventType::RightMouseDragged
                        | CGEventType::LeftMouseUp
                        | CGEventType::RightMouseUp
                );
            if !inside && !captured {
                if down != 0 {
                    self.send_overview(super::mission_control::Event::Dismiss);
                } else if event_type == CGEventType::MouseMoved {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::Move(point),
                    ));
                }
                return true;
            }
            self.overview_buttons.set((self.overview_buttons.get() | down) & !up);
        }
        match event_type {
            ty if ty.0 == gesture::CGS_EVENT_GESTURE || ty.0 == gesture::CGS_EVENT_DOCK_CONTROL => {
                if self.mission_control_active.get() {
                    if !self.overview_contains(CGEvent::location(Some(event))) {
                        return true;
                    }
                    if ty.0 == gesture::CGS_EVENT_GESTURE
                        && let Some(native) = NSEvent::eventWithCGEvent(event)
                    {
                        let point = CGEvent::location(Some(event));
                        let input = match native.r#type() {
                            NSEventType::Magnify => {
                                let factor = 1. + native.magnification();
                                (factor.is_finite() && factor > 0.).then_some(
                                    super::mission_control::Input::Magnify { point, factor },
                                )
                            }
                            NSEventType::SmartMagnify => {
                                Some(super::mission_control::Input::Click(point))
                            }
                            _ => None,
                        };
                        if let Some(input) = input {
                            self.send_overview(super::mission_control::Event::Input(input));
                        }
                    }
                    false
                } else {
                    self.native_gesture_forward(ty, event, proxy)
                }
            }
            CGEventType::KeyDown | CGEventType::KeyUp | CGEventType::FlagsChanged => {
                if event::is_rift_synthetic_event(event) {
                    return true;
                }
                if event_type == CGEventType::KeyDown {
                    self.events_tx.send(Event::KeyboardInput);
                    // The user's hand on the keyboard, synthetic keys being
                    // filtered out above: what tells a cmd-tab that follows a
                    // click apart from the click itself (IN-03).
                    event::note_key_pressed();
                }
                if shortcut_recorder_is_frontmost() {
                    self.state
                        .borrow_mut()
                        .reconcile_after_event_tap_reenabled(CGEvent::flags(Some(event)));
                    return true;
                }
                self.handle_keyboard_event(event_type, event, &mut self.state.borrow_mut())
            }
            CGEventType::ScrollWheel if self.mission_control_active.get() => {
                let continuous = CGEvent::integer_value_field(
                    Some(event),
                    CGEventField::ScrollWheelEventIsContinuous,
                ) != 0;
                let (x, y, scale) = if continuous {
                    (
                        CGEventField::ScrollWheelEventPointDeltaAxis2,
                        CGEventField::ScrollWheelEventPointDeltaAxis1,
                        1.0,
                    )
                } else {
                    (
                        CGEventField::ScrollWheelEventDeltaAxis2,
                        CGEventField::ScrollWheelEventDeltaAxis1,
                        16.0,
                    )
                };
                let flags = CGEvent::flags(Some(event));
                let point = CGEvent::location(Some(event));
                let delta = overview_scroll_delta(
                    CGPoint::new(
                        CGEvent::double_value_field(Some(event), x) * scale,
                        CGEvent::double_value_field(Some(event), y) * scale,
                    ),
                    flags,
                );
                let input =
                    if flags.intersects(CGEventFlags::MaskCommand | CGEventFlags::MaskControl) {
                        super::mission_control::Input::Zoom { point, delta }
                    } else {
                        super::mission_control::Input::Scroll { point, delta }
                    };
                self.send_overview(super::mission_control::Event::Input(input));
                false
            }
            CGEventType::ScrollWheel => self.native_gesture_forward(event_type, event, proxy),
            CGEventType::MouseMoved => self.on_mouse_moved(event, CGEvent::location(Some(event))),
            CGEventType::LeftMouseDragged | CGEventType::RightMouseDragged => {
                if self.mission_control_active.get() && event_type == CGEventType::LeftMouseDragged
                {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::PointerDrag(CGEvent::location(Some(event))),
                    ));
                    // Keep the hardware cursor moving without delivering a drag to apps.
                    CGEvent::set_type(Some(event), CGEventType::MouseMoved);
                    return true;
                }
                if self.mission_control_active.get() {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::Pan(CGEvent::location(Some(event))),
                    ));
                    CGEvent::set_type(Some(event), CGEventType::MouseMoved);
                    return true;
                }
                let button = if event_type == CGEventType::LeftMouseDragged {
                    crate::actor::drag::MouseButton::Left
                } else {
                    crate::actor::drag::MouseButton::Right
                };
                let point = self
                    .maybe_horizontal_mouse_warp(event)
                    .unwrap_or_else(|| CGEvent::location(Some(event)));
                if button == crate::actor::drag::MouseButton::Left
                    && self.maybe_begin_float_takeover(point)
                {
                    return false;
                }
                let captured = self.state.borrow().captured_button == Some(button);
                if captured {
                    self.publish_captured_motion(point, false);
                } else if button == crate::actor::drag::MouseButton::Left
                    && self.native_motion_active.load(Ordering::Acquire)
                {
                    let publisher = &self.drag_motion_publisher;
                    if publisher.publish(crate::actor::drag::DragMotion { point }) {
                        self.events_tx.send(Event::DragMotionPending(publisher.clone()));
                    }
                }
                !captured
            }
            CGEventType::LeftMouseDown | CGEventType::RightMouseDown => {
                let mut state = self.state.borrow_mut();
                if state.hide_count > 0 {
                    state.show_mouse();
                }
                if self.mission_control_active.get() && event_type == CGEventType::LeftMouseDown {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::PointerDown(CGEvent::location(Some(event))),
                    ));
                    return false;
                }
                if self.mission_control_active.get() {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::BeginPan(CGEvent::location(Some(event))),
                    ));
                    return false;
                }
                let button = if event_type == CGEventType::LeftMouseDown {
                    crate::actor::drag::MouseButton::Left
                } else {
                    crate::actor::drag::MouseButton::Right
                };
                let point = CGEvent::location(Some(event));
                let flags = CGEvent::flags(Some(event));
                self.pending_float_grab.set(None);
                // The fork's modifier drags claim the whole gesture, so the
                // press must not reach the application: otherwise it sees a
                // click (and often a focus or selection change) under every
                // drag. The window is resolved once, here, and held for the
                // gesture (DR-15).
                if let Some(action) = fork_modifier_drag(&state, button, flags) {
                    // The under-pointer field is populated for left-button
                    // events but comes back empty for right-button ones,
                    // which is why a right-drag looked like it was never
                    // captured at all: ask the window server instead.
                    match mouse_window_hint(event).or_else(window_server::window_under_cursor) {
                        Some(window) => {
                            info!(?button, ?action, ?window, "Modifier drag: beginning");
                            state.captured_button = Some(button);
                            self.captured_motion_woke.set(None);
                            self.events_tx.send(Event::ModifierMouseDown {
                                button,
                                point,
                                action,
                                window: Some(window),
                            });
                            return false;
                        }
                        None => info!(
                            ?button,
                            "Modifier drag: nothing under the pointer that the window server \
                             will name; no drag started"
                        ),
                    }
                }
                // Upstream's own `[settings.drag_drop]` binding, off by default
                // in this fork (decision 8), with upstream's matching.
                let action = if button == crate::actor::drag::MouseButton::Left {
                    state.mouse_settings.action1
                } else {
                    state.mouse_settings.action2
                };
                if state.event_processing_enabled
                    && state.mouse_features_enabled
                    && action != MouseAction::None
                    && mouse_modifier_held(state.mouse_settings.modifier, flags)
                {
                    state.captured_button = Some(button);
                    self.captured_motion_woke.set(None);
                    self.events_tx.send(Event::ModifierMouseDown {
                        button,
                        point,
                        action: action.into(),
                        window: None,
                    });
                    return false;
                }
                if button != crate::actor::drag::MouseButton::Left
                    || !state.event_processing_enabled
                {
                    return true;
                }
                // A press on the boundary between two tiles: rift takes the
                // whole gesture, swallowed outright rather than deferred to a
                // drag threshold, or the app would start its own edge resize
                // on the press and fight the layout for the length of the
                // drag (DR-23). The settings are passed in: this arm already
                // holds the state mutably, and borrowing it again panicked
                // the input thread on the first click.
                if let Some((wsid, horizontal, vertical)) =
                    tile_edge_at(&self.tile_frames.borrow(), point, &state.mouse)
                {
                    debug!(wsid, ?horizontal, ?vertical, "grabbing a tile edge");
                    state.captured_button = Some(button);
                    self.captured_motion_woke.set(None);
                    self.events_tx.send(Event::EdgeMouseDown {
                        window: WindowServerId::new(wsid),
                        point,
                        horizontal,
                        vertical,
                    });
                    return false;
                }
                // A press on a float's grab strip is remembered, and reaches
                // the app: it is a click until it travels (DR-13). The window
                // under the point comes from the window server, because the
                // strips alone ignore which float is in front.
                if state.mouse.takeover_float_drags
                    && let Some(wsid) =
                        mouse_window_hint(event).or_else(window_server::window_under_cursor)
                    && let Some(&(id, pid, _)) =
                        self.float_strips.borrow().iter().find(|(id, ..)| *id == wsid.as_u32())
                    && let Some(frame) = window_server::live_window_frame(wsid)
                    && point.x >= frame.origin.x
                    && point.x < frame.origin.x + frame.size.width
                    && point.y >= frame.origin.y
                    && point.y < frame.origin.y + FLOAT_STRIP_HEIGHT.min(frame.size.height)
                {
                    self.pending_float_grab.set(Some((point, id, pid)));
                }
                true
            }
            CGEventType::LeftMouseUp | CGEventType::RightMouseUp => {
                if event_type == CGEventType::LeftMouseUp && self.mission_control_active.get() {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::PointerUp(CGEvent::location(Some(event))),
                    ));
                    return false;
                }
                if self.mission_control_active.get() {
                    self.send_overview(super::mission_control::Event::Input(
                        super::mission_control::Input::EndPan(CGEvent::location(Some(event))),
                    ));
                    return false;
                }
                let button = if event_type == CGEventType::LeftMouseUp {
                    crate::actor::drag::MouseButton::Left
                } else {
                    crate::actor::drag::MouseButton::Right
                };
                let captured = self.state.borrow().captured_button == Some(button);
                // A release before the takeover threshold was a click, and the
                // app already has it.
                self.pending_float_grab.set(None);
                if captured {
                    // The gesture's last position reaches the reactor before
                    // the release does, never paced away: the reactor ends the
                    // drag at the release, and a position after it would find
                    // no drag to apply it to (DR-21).
                    self.publish_captured_motion(CGEvent::location(Some(event)), true);
                }
                // Native AX moves/resizes acquire drag state even with drag/drop disabled.
                // Always deliver releases so that state cannot keep layout writes blocked.
                self.events_tx.send(Event::MouseUp(button));
                if captured {
                    self.state.borrow_mut().captured_button = None;
                }
                !captured
            }
            _ => true,
        }
    }

    /// Hands a captured drag's pointer to the reactor, waking it at most once
    /// every `MODIFIER_DRAG_INTERVAL`; a sample in between is kept for the
    /// next wake. `last` is the release, which always goes.
    fn publish_captured_motion(&self, point: CGPoint, last: bool) {
        let publisher = &self.drag_motion_publisher;
        let motion = crate::actor::drag::DragMotion { point };
        let due = last
            || self
                .captured_motion_woke
                .get()
                .is_none_or(|at| at.elapsed() >= MODIFIER_DRAG_INTERVAL);
        if !due {
            publisher.store(motion);
            return;
        }
        if publisher.publish(motion) {
            self.events_tx.send(Event::DragMotionPending(publisher.clone()));
            self.captured_motion_woke.set(Some(std::time::Instant::now()));
        }
    }

    /// Turns a pending float-strip grab into a rift-driven move once the
    /// pointer has travelled past the click threshold (DR-13).
    ///
    /// The app keeps the press as a completed click -- a synthetic release
    /// is posted at the press point -- and never sees the drag; rift moves
    /// the window through the modifier-drag machinery. An app that animates
    /// its own drag (Warp's tab bar) otherwise fights macOS over the display
    /// seam -- the vibrating, snapping drag -- while rift's moves cross it
    /// cleanly.
    fn maybe_begin_float_takeover(&self, point: CGPoint) -> bool {
        let Some((down, wsid, pid)) = self.pending_float_grab.get() else {
            return false;
        };
        if (point.x - down.x).abs() + (point.y - down.y).abs() < TAKEOVER_THRESHOLD {
            return false;
        }
        self.pending_float_grab.set(None);
        debug!(wsid, ?down, "taking over a float drag from its grab strip");
        let _ = event::post_synthetic_left_mouse_up(pid, down);
        self.state.borrow_mut().captured_button = Some(crate::actor::drag::MouseButton::Left);
        self.captured_motion_woke.set(None);
        self.events_tx.send(Event::ModifierMouseDown {
            button: crate::actor::drag::MouseButton::Left,
            point: down,
            action: MouseDragAction::Move,
            window: Some(WindowServerId::new(wsid)),
        });
        // The movement already made, so the window catches up to the pointer
        // instead of starting from the press point.
        self.publish_captured_motion(point, true);
        true
    }

    fn finish_overview_hotkey(&self) {
        let Some(hotkey) = self.overview_hotkey.get() else {
            return;
        };
        let modifiers = CGEventFlags::MaskCommand
            | CGEventFlags::MaskControl
            | CGEventFlags::MaskAlternate
            | CGEventFlags::MaskShift
            | CGEventFlags::MaskSecondaryFn;
        if self.mission_control_active.get()
            && hotkey.trigger.is_none()
            && !hotkey.flags.intersects(modifiers)
        {
            self.overview_hotkey.set(None);
            self.send_overview(super::mission_control::Event::Input(
                super::mission_control::Input::Activate,
            ));
        }
    }

    fn send_overview(&self, event: super::mission_control::Event) {
        if let Some(tx) = &*self.mission_control_tx.borrow() {
            tx.send(event);
        }
    }

    /// Handle mouse moves without running the generic mouse/keyboard path.
    ///
    /// Mouse moves are usually the most frequent events delivered to this tap.
    /// In particular, do not read CGEvent flags for every hardware event: the
    /// keyboard and flags-changed events already maintain modifier state, and
    /// the sampled move path below is sufficient as a recovery check.
    fn on_mouse_moved(&self, event: &CGEvent, loc: CGPoint) -> bool {
        let mut state = self.state.borrow_mut();
        if !state.event_processing_enabled && !self.mission_control_active.get() {
            return true;
        }
        if state.hide_count > 0 {
            state.show_mouse();
        }
        self.mouse_location.set(loc);
        if self.mission_control_active.get() {
            self.send_overview(super::mission_control::Event::Input(
                super::mission_control::Input::Move(loc),
            ));
            return true;
        }

        // Recover modifier state at the sampled rate instead of once per raw
        // mouse event. Normal modifier transitions arrive through
        // FlagsChanged; this is only the defensive reconciliation path for
        // events lost while macOS UI interrupts the tap.
        if self.disable_hotkey.borrow().is_some() || state.mouse_features_enabled {
            let flags = CGEvent::flags(Some(event));
            if flags != state.current_flags {
                state.current_flags = flags;
                state.reconcile_modifier_keys();
                self.refresh_disable_hotkey_state(&mut state);
            }
        }

        // Publish positions only. WindowServer hit testing and focus eligibility
        // belong on the reactor, outside the synchronous input callback.
        if state.focus_follows_mouse_config_enabled
            && state.focus_follows_mouse_enabled
            && !state.disable_hotkey_active
            && state.captured_button.is_none()
            && !mouse_modifier_held(state.mouse_settings.modifier, state.current_flags)
        {
            // Secondary pointer consumers above do not participate in focus
            // suppression or window resolution.
            drop(state);
            self.on_mouse_focus(loc);
        }

        true
    }

    fn on_mouse_focus(&self, loc: CGPoint) {
        _ = self.mouse_focus_publisher.publish(&self.events_tx, loc);
    }

    fn maybe_horizontal_mouse_warp(&self, event: &CGEvent) -> Option<CGPoint> {
        self.horizontal_mouse_warp.get()?;
        if !self.state.borrow().event_processing_enabled {
            return None;
        }
        let point = CGEvent::location(Some(event));
        let delta = CGEvent::integer_value_field(Some(event), CGEventField::MouseEventDeltaX);
        let target = horizontal_warp_target(&self.warp_screens.borrow(), point, delta)?;
        if let Err(error) = event::warp_mouse(target) {
            warn!(?error, "Horizontal mouse warp failed");
            return None;
        }
        CGEvent::set_location(Some(event), target);
        Some(target)
    }

    #[inline]
    fn admit_mouse_move(&self, event: &CGEvent) -> Option<CGPoint> {
        let timestamp = CGEvent::timestamp(Some(event));
        let last_timestamp = self.mouse_move_last_timestamp.get();
        if last_timestamp.is_some_and(|last| {
            timestamp
                .checked_sub(last)
                .is_some_and(|elapsed| elapsed < self.mouse_move_min_interval_ticks.get())
        }) {
            return None;
        }
        self.mouse_move_last_timestamp.set(Some(timestamp));
        Some(CGEvent::location(Some(event)))
    }

    fn handle_keyboard_event(
        &self,
        event_type: CGEventType,
        event: &CGEvent,
        state: &mut State,
    ) -> bool {
        let key_code_opt = key_code_from_event(event);

        // FlagsChanged must be interpreted using the flags from this event,
        // rather than the previous event's modifier state.
        let flags = CGEvent::flags(Some(event));
        state.current_flags = flags;
        if let Some(mut hotkey) = self.overview_hotkey.get() {
            if event_type == CGEventType::KeyUp && hotkey.trigger == key_code_opt {
                hotkey.trigger = None;
            }
            hotkey.flags = flags;
            self.overview_hotkey.set(Some(hotkey));
            self.finish_overview_hotkey();
        }

        if let Some(key_code) = key_code_opt {
            match event_type {
                CGEventType::KeyDown => {
                    if self
                        .disable_hotkey
                        .borrow()
                        .as_ref()
                        .is_some_and(|key| key.key_code == key_code)
                    {
                        state.note_key_down(key_code);
                    }
                }
                CGEventType::KeyUp => state.note_key_up(key_code),
                CGEventType::FlagsChanged => state.note_flags_changed(key_code),
                _ => {}
            }
        }
        self.refresh_disable_hotkey_state(state);

        if event_type == CGEventType::KeyDown {
            use super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
            let overview_active = self.mission_control_active.get();
            if let Some(key_code) = key_code_opt {
                let hotkey = Hotkey::new(
                    modifiers_from_flags_with_keys(state.current_flags, &state.pressed_keys),
                    key_code,
                );
                if overview_active && let Some(command) = self.overview_keys.borrow().get(&hotkey) {
                    self.send_overview(OverviewEvent::Input(match command {
                        OverviewCommand::ZoomIn => OverviewInput::ZoomStep(1),
                        OverviewCommand::ZoomOut => OverviewInput::ZoomStep(-1),
                        OverviewCommand::ActualSize => OverviewInput::ZoomStep(0),
                        OverviewCommand::FitWorkspace => OverviewInput::FitWorkspace,
                        OverviewCommand::FitAllWorkspaces => OverviewInput::FitAllWorkspaces,
                    }));
                    return false;
                }
                let active_mode = self.active_mode.get();
                let bindings = self.hotkeys.borrow();
                if let Some(commands) = bindings.get(active_mode).and_then(|map| map.get(&hotkey)) {
                    // A held key generates repeated KeyDown events. Hotkeys
                    // are press-triggered, so dispatching those repeats can
                    // execute a command over and over. This is especially
                    // surprising for workspace_auto_back_and_forth, where
                    // each repeat toggles back to the other workspace.
                    let is_repeat = CGEvent::integer_value_field(
                        Some(event),
                        CGEventField::KeyboardEventAutorepeat,
                    ) != 0;
                    if is_repeat {
                        return false;
                    }
                    if commands.iter().any(|cmd| {
                        matches!(
                            cmd,
                            WmCommand::Wm(
                                wm_controller::WmCmd::ShowMissionControlAll
                                    | wm_controller::WmCmd::ShowMissionControlCurrent
                            )
                        )
                    }) {
                        self.overview_hotkey.set(
                            (self.activate_on_hotkey_release.get()
                                && !self.mission_control_active.get())
                            .then_some(OverviewHotkey { trigger: Some(key_code), flags }),
                        );
                    } else if commands.iter().any(|cmd| {
                        matches!(cmd, WmCommand::Wm(wm_controller::WmCmd::DismissMissionControl))
                    }) {
                        self.overview_hotkey.set(None);
                    }
                    for cmd in commands {
                        if self.mission_control_active.get()
                            && let Some(input) = super::mission_control::Input::from_command(cmd)
                        {
                            self.send_overview(super::mission_control::Event::Input(input));
                            continue;
                        }
                        match cmd {
                            WmCommand::Wm(wm_controller::WmCmd::BindingMode(target)) => {
                                self.transition_binding_mode(target);
                            }
                            WmCommand::ReactorCommand(command) => {
                                self.events_tx.send(Event::Command(command.clone()))
                            }
                            _ => self.wm_sender.send(WmEvent::Command(cmd.clone())),
                        }
                    }
                    return false;
                }
            }
            if overview_active
                && let Some(input) = OverviewInput::from_keycode(
                    CGEvent::integer_value_field(Some(event), CGEventField::KeyboardEventKeycode)
                        as u16,
                    flags,
                )
            {
                if matches!(input, OverviewInput::Dismiss | OverviewInput::Activate) {
                    self.overview_hotkey.set(None);
                }
                self.send_overview(OverviewEvent::Input(input));
                return false;
            }
        }

        true
    }

    fn active_binding_mode(&self) -> String {
        self.binding_mode_specs
            .borrow()
            .get(self.active_mode.get())
            .map(|(name, _)| name.clone())
            .unwrap_or_else(|| "default".into())
    }

    fn notify_binding_mode_changed(&self, previous_mode: String) {
        let mode = self.active_binding_mode();
        if mode != previous_mode {
            self.events_tx.send(Event::BindingModeChanged { mode });
        }
    }

    fn install_binding_specs(&self, specs: BindingModeSpecs) {
        let previous_mode = self.active_binding_mode();
        let indices = specs
            .iter()
            .enumerate()
            .map(|(index, (name, _))| (name.clone(), index))
            .collect();
        *self.binding_mode_specs.borrow_mut() = specs;
        *self.mode_indices.borrow_mut() = indices;
        self.active_mode.set(0);
        self.notify_binding_mode_changed(previous_mode);
        if self.hotkeys_active.get() {
            self.rebuild_binding_maps();
        }
    }

    fn transition_binding_mode(&self, target: &str) {
        if let Some(&index) = self.mode_indices.borrow().get(target) {
            let previous_mode = self.active_binding_mode();
            self.active_mode.set(index);
            self.notify_binding_mode_changed(previous_mode);
        }
    }

    fn rebuild_overview_keys(&self, settings: &MissionControlSettings) {
        let mut bindings = self.overview_keys.borrow_mut();
        bindings.clear();
        if !settings.enabled {
            return;
        }
        for (spec, command) in settings.keymap() {
            let Ok(hotkey) = Hotkey::from_str(spec) else {
                warn!(%spec, "Skipping Overview shortcut that no longer resolves for current keyboard layout");
                continue;
            };
            let modifiers = hotkey.modifiers.expand_to_specific();
            if modifiers
                .iter()
                .any(|&m| bindings.contains_key(&Hotkey::new(m, hotkey.key_code)))
            {
                warn!(%spec, "Skipping overlapping Overview shortcut for current keyboard layout");
                continue;
            }
            bindings
                .extend(modifiers.into_iter().map(|m| (Hotkey::new(m, hotkey.key_code), *command)));
        }
    }

    fn rebuild_binding_maps(&self) {
        let specs = self.binding_mode_specs.borrow();
        let mut maps = Vec::with_capacity(specs.len());
        for (mode, bindings) in specs.iter() {
            let mut map: HashMap<Hotkey, Vec<WmCommand>> = HashMap::default();
            for (spec, command) in bindings {
                let Ok(hotkey) = Hotkey::from_str(spec) else {
                    warn!(%spec, %mode, "Skipping hotkey that no longer resolves for current keyboard layout");
                    continue;
                };
                let mut insert = |hotkey| {
                    let entry = map.entry(hotkey).or_default();
                    if !entry.contains(command) {
                        entry.push(command.clone());
                    }
                };
                if hotkey.modifiers.has_generic_modifiers() {
                    for modifiers in hotkey.modifiers.expand_to_specific() {
                        insert(Hotkey::new(modifiers, hotkey.key_code));
                    }
                } else {
                    insert(hotkey);
                }
            }
            maps.push(map);
        }
        trace!("Updated hotkey maps for current keyboard layout: {}", maps.len());
        *self.hotkeys.borrow_mut() = maps;
    }
}

fn overview_scroll_delta(delta: CGPoint, flags: CGEventFlags) -> CGPoint {
    if flags.contains(CGEventFlags::MaskShift) {
        CGPoint::new(
            if delta.y.abs() >= delta.x.abs() {
                delta.y
            } else {
                delta.x
            },
            0.0,
        )
    } else {
        delta
    }
}

unsafe extern "C-unwind" fn input_callback(
    proxy: CGEventTapProxy,
    event_type: CGEventType,
    event_ref: core::ptr::NonNull<CGEvent>,
    user_info: *mut std::ffi::c_void,
) -> *mut CGEvent {
    if user_info.is_null() {
        return event_ref.as_ptr();
    }
    let ctx = unsafe { &*(user_info as *const CallbackCtx) };
    let event = unsafe { event_ref.as_ref() };

    // Keep rejected high-frequency mouse events out of catch_unwind and the
    // actor/state path. Edge crossings are checked before sampling so a quick
    // movement cannot stall at the edge.
    let this = unsafe { &*ctx.this };
    let mouse_point = if event_type == CGEventType::MouseMoved {
        let warped = if this.mission_control_active.get() {
            None
        } else {
            this.maybe_horizontal_mouse_warp(event)
        };
        match this.admit_mouse_move(event) {
            Some(point) => Some(warped.unwrap_or(point)),
            None => {
                return event_ref.as_ptr();
            }
        }
    } else {
        None
    };

    let was_holding = this.gesture_filter.borrow().hold_deadline().is_some();
    let tap_entered = std::time::Instant::now();
    let result = std::panic::catch_unwind(AssertUnwindSafe(|| {
        if let Some(point) = mouse_point {
            this.on_mouse_moved(event, point)
        } else {
            this.on_event(event_type, event, Some(proxy))
        }
    }));

    // The tap sits in the input latency path of every application. Keep a
    // record of anything it did that an app could feel: an event it consumed,
    // or a callback slow enough to delay delivery (TR-02). The harnesses read
    // `tap` as `[CGEventType's Debug, consumed, microseconds]`.
    if crate::sys::trace::is_recording() {
        let us = tap_entered.elapsed().as_micros() as u64;
        let consumed = matches!(result, Ok(false));
        if consumed || us > 1_000 {
            crate::sys::trace::act("tap", &(format!("{event_type:?}"), consumed, us));
        }
    }

    if !was_holding && this.gesture_filter.borrow().hold_deadline().is_some() {
        let _ = ctx.recovery_tx.send(Recovery::NativeGestureHeld);
    }
    match result {
        Ok(true) => event_ref.as_ptr(),
        Ok(false) => core::ptr::null_mut(),
        Err(_) => event_ref.as_ptr(),
    }
}

unsafe extern "C-unwind" fn event_tap_reenabled(user_info: *mut std::ffi::c_void) {
    if user_info.is_null() {
        return;
    }
    let ctx = unsafe { &*(user_info as *const CallbackCtx) };
    if std::panic::catch_unwind(AssertUnwindSafe(|| {
        unsafe { &*ctx.this }.reconcile_after_tap_reenabled()
    }))
    .is_err()
    {
        error!("Panic while reconciling input state after event tap recovery");
    }
}

unsafe extern "C-unwind" fn event_tap_invalidated(user_info: *mut std::ffi::c_void) {
    if user_info.is_null() {
        return;
    }
    let ctx = unsafe { &*(user_info as *const CallbackCtx) };
    let _ = ctx.recovery_tx.send(Recovery::TapInvalidated(ctx.tap_generation));
}

impl State {
    fn hide_mouse(&mut self) {
        if let Err(e) = event::hide_mouse() {
            warn!("Failed to hide mouse: {e:?}");
        }
        self.hide_count += 1;
    }

    fn show_mouse(&mut self) {
        while self.hide_count > 0 {
            if let Err(e) = event::show_mouse() {
                warn!("Failed to show mouse: {e:?}");
            }
            self.hide_count -= 1;
        }
    }

    fn note_key_down(&mut self, key_code: KeyCode) { self.pressed_keys.insert(key_code); }

    fn note_key_up(&mut self, key_code: KeyCode) { self.pressed_keys.remove(&key_code); }

    fn note_flags_changed(&mut self, key_code: KeyCode) {
        if !is_modifier_key(key_code) {
            return;
        }
        // Use the device-dependent side bit; the family-wide mask cannot
        // distinguish (for example) AltLeft from AltRight.
        if modifier_key_is_active(self.current_flags, key_code) {
            self.pressed_keys.insert(key_code);
        } else {
            self.pressed_keys.remove(&key_code);
        }
    }

    fn reconcile_modifier_keys(&mut self) {
        self.pressed_keys.retain(|key| {
            if is_modifier_key(*key) {
                modifier_key_is_active(self.current_flags, *key)
            } else {
                true // non-modifier keys are not reconciled here
            }
        });
    }

    fn reconcile_after_event_tap_reenabled(&mut self, flags: CGEventFlags) {
        // Any key-up may have occurred while the tap was disabled. Discard the
        // edge-triggered cache and use the authoritative live modifier state.
        self.pressed_keys.clear();
        self.current_flags = flags;
    }

    fn compute_disable_hotkey_active(&self, target: &Hotkey) -> bool {
        let active_mods = modifiers_from_flags_with_keys(self.current_flags, &self.pressed_keys);

        let check_modifier = |left: Modifiers, right: Modifiers| -> bool {
            let target_has_left = target.modifiers.contains(left);
            let target_has_right = target.modifiers.contains(right);
            let active_has_left = active_mods.contains(left);
            let active_has_right = active_mods.contains(right);

            if target_has_left && target_has_right {
                active_has_left || active_has_right
            } else if target_has_left {
                active_has_left
            } else if target_has_right {
                active_has_right
            } else {
                true
            }
        };

        let shift_ok = check_modifier(Modifiers::SHIFT_LEFT, Modifiers::SHIFT_RIGHT);
        let ctrl_ok = check_modifier(Modifiers::CONTROL_LEFT, Modifiers::CONTROL_RIGHT);
        let alt_ok = check_modifier(Modifiers::ALT_LEFT, Modifiers::ALT_RIGHT);
        let meta_ok = check_modifier(Modifiers::META_LEFT, Modifiers::META_RIGHT);

        if !(shift_ok && ctrl_ok && alt_ok && meta_ok) {
            return false;
        }

        self.base_key_active(target.key_code)
    }

    fn base_key_active(&self, key_code: KeyCode) -> bool {
        if is_modifier_key(key_code) {
            modifier_key_is_active(self.current_flags, key_code)
        } else {
            self.pressed_keys.contains(&key_code)
        }
    }
}

/// Single modifiers match while held; combinations reject extra modifiers, including Fn.
/// As with hotkeys, Caps Lock is ignored and either a family or left/right bit counts.
fn mouse_modifier_held(modifier: MouseModifier, flags: CGEventFlags) -> bool {
    match modifier {
        MouseModifier::Fn => flags.contains(CGEventFlags::MaskSecondaryFn),
        MouseModifier::Keys(keys) => {
            let held = modifiers_from_flags(flags);

            if keys.family_count() == 1 {
                held.contains(keys)
            } else {
                held == keys && !flags.contains(CGEventFlags::MaskSecondaryFn)
            }
        }
    }
}

/// The `[settings.mouse]` action this press starts, if it is one.
///
/// The held modifiers must match the configured set exactly. A subset would
/// fire on a bare click; a superset would steal, say, Cmd+Alt+click from the
/// application underneath (DR-15). The ways a press can fail to start a drag
/// are one symptom from the outside -- the gesture sometimes does nothing --
/// so each is said at INFO; a press is rare enough to say something about.
fn fork_modifier_drag(
    state: &State,
    button: crate::actor::drag::MouseButton,
    flags: CGEventFlags,
) -> Option<MouseDragAction> {
    let modifier = state.mouse.modifier?.0;
    let held = modifiers_from_flags(flags);
    if held != modifier {
        if held != Modifiers::empty() {
            info!(
                ?held,
                want = ?modifier,
                "Modifier drag: held modifiers do not match the configured set"
            );
        }
        return None;
    }
    if !state.event_processing_enabled {
        info!("Modifier drag: event processing is disabled; no drag started");
        return None;
    }
    let button = match button {
        crate::actor::drag::MouseButton::Left => MouseDragButton::Left,
        crate::actor::drag::MouseButton::Right => MouseDragButton::Right,
    };
    let Some((_, action)) = state.mouse.action_for(button) else {
        info!(
            ?button,
            "Modifier drag: no action configured for this button; no drag started"
        );
        return None;
    };
    Some(action)
}

/// The window the event says is under the pointer, which the window server
/// fills in for left-button events.
#[inline]
fn mouse_window_hint(event: &CGEvent) -> Option<WindowServerId> {
    let field_value =
        CGEvent::integer_value_field(Some(event), CGEventField::MouseEventWindowUnderMousePointer);
    u32::try_from(field_value).ok().filter(|id| *id != 0).map(WindowServerId::new)
}

/// Which tile edge, if any, a press grabbed: the window and the edges to
/// move, `Some(true)` on an axis for the near edge (left, top), `Some(false)`
/// for the far one, `None` for an axis not dragged. A press near a corner
/// grabs both.
///
/// Only *interior* boundaries count, ones with another tile across the
/// gutter. The outer rim of the layout has nothing to trade space with, so
/// grabbing it would only swallow the app's own edge resize. The press is
/// tested against the frames the reactor pushed, because with inner gaps the
/// press that grabs a boundary usually lands in the gutter, inside neither
/// window.
fn tile_edge_at(
    frames: &[(u32, i32, CGRect)],
    loc: CGPoint,
    mouse: &MouseSettings,
) -> Option<(u32, Option<bool>, Option<bool>)> {
    if !mouse.edge_resize {
        return None;
    }
    let tol = mouse.edge_grab_px;
    // A boundary is interior when some other tile's opposite edge sits across
    // the gutter from it. The gutter is whatever the inner gap is, so rather
    // than read the config here, accept any neighbour within a generous span:
    // a false negative only means the drag is left to the app.
    const NEIGHBOUR_SPAN: f64 = 64.0;
    let faces = |a: f64, b: f64| (a - b).abs() <= NEIGHBOUR_SPAN;

    for &(wsid, _, f) in frames {
        let (l, r) = (f.origin.x, f.origin.x + f.size.width);
        let (t, b) = (f.origin.y, f.origin.y + f.size.height);
        // The pointer has to be beside the window on the other axis, or every
        // press in a distant corner of the screen would match.
        let within_y = loc.y >= t - tol && loc.y <= b + tol;
        let within_x = loc.x >= l - tol && loc.x <= r + tol;

        let mut horizontal = None;
        if within_y {
            if (loc.x - l).abs() <= tol
                && frames.iter().any(|&(o, _, g)| o != wsid && faces(g.origin.x + g.size.width, l))
            {
                horizontal = Some(true);
            } else if (loc.x - r).abs() <= tol
                && frames.iter().any(|&(o, _, g)| o != wsid && faces(g.origin.x, r))
            {
                horizontal = Some(false);
            }
        }

        let mut vertical = None;
        if within_x {
            if (loc.y - t).abs() <= tol
                && frames
                    .iter()
                    .any(|&(o, _, g)| o != wsid && faces(g.origin.y + g.size.height, t))
            {
                vertical = Some(true);
            } else if (loc.y - b).abs() <= tol
                && frames.iter().any(|&(o, _, g)| o != wsid && faces(g.origin.y, b))
            {
                vertical = Some(false);
            }
        }

        if horizontal.is_some() || vertical.is_some() {
            return Some((wsid, horizontal, vertical));
        }
    }
    None
}

/// The button a mouse event is of, for the press, drag and release of both
/// buttons and nothing else.
#[inline]
fn mouse_button_of(event_type: CGEventType) -> Option<crate::actor::drag::MouseButton> {
    match event_type {
        CGEventType::LeftMouseDown | CGEventType::LeftMouseDragged | CGEventType::LeftMouseUp => {
            Some(crate::actor::drag::MouseButton::Left)
        }
        CGEventType::RightMouseDown
        | CGEventType::RightMouseDragged
        | CGEventType::RightMouseUp => Some(crate::actor::drag::MouseButton::Right),
        _ => None,
    }
}

/// Keeps the process-wide button state the tap owns: down from a press or a
/// drag of either button until a release, the button that release was of,
/// and the end of any key press noted since the last one.
fn note_button_state(event_type: CGEventType) {
    match event_type {
        CGEventType::LeftMouseDown
        | CGEventType::RightMouseDown
        | CGEventType::LeftMouseDragged
        | CGEventType::RightMouseDragged => event::set_mouse_state(event::MouseState::Down),
        CGEventType::LeftMouseUp | CGEventType::RightMouseUp => {
            event::set_mouse_state(event::MouseState::Up);
            event::set_last_mouse_up_was_left(event_type == CGEventType::LeftMouseUp);
            event::note_mouse_up();
        }
        _ => {}
    }
}

#[inline]
fn mouse_move_sampling_profile(low_power_mode: bool) -> u64 {
    let interval_ns = if low_power_mode {
        MOUSE_MOVE_MIN_INTERVAL_NS_LOW_POWER
    } else {
        MOUSE_MOVE_MIN_INTERVAL_NS_NORMAL
    };
    // HID CGEvent timestamps use Mach ticks, unlike Session timestamps.
    // Convert the interval during configuration, not each hardware event.
    #[repr(C)]
    struct Timebase {
        numer: u32,
        denom: u32,
    }
    unsafe extern "C" {
        fn mach_timebase_info(info: *mut Timebase) -> i32;
    }
    let mut timebase = Timebase { numer: 0, denom: 0 };
    let status = unsafe { mach_timebase_info(&mut timebase) };
    assert!(status == 0 && timebase.numer != 0 && timebase.denom != 0);
    interval_in_ticks(interval_ns, timebase.numer, timebase.denom)
}

const WARP_EDGE_THRESHOLD: f64 = 3.0;
const WARP_LANDING_INSET: f64 = 6.0;

fn sort_warp_screens(screens: &mut [CGRect], direction: Option<HorizontalMouseWarp>) {
    screens.sort_by(|a, b| {
        let order = a
            .origin
            .y
            .total_cmp(&b.origin.y)
            .then_with(|| a.origin.x.total_cmp(&b.origin.x));
        if direction == Some(HorizontalMouseWarp::BottomToTop) {
            order.reverse()
        } else {
            order
        }
    });
}

fn horizontal_warp_target(screens: &[CGRect], point: CGPoint, delta_x: i64) -> Option<CGPoint> {
    if delta_x == 0 {
        return None;
    }
    let index = screens.iter().position(|screen| {
        point.x >= screen.origin.x
            && point.x < screen.origin.x + screen.size.width
            && point.y >= screen.origin.y
            && point.y < screen.origin.y + screen.size.height
    })?;
    let source = screens[index];
    let right = delta_x > 0;
    if right && point.x < source.origin.x + source.size.width - WARP_EDGE_THRESHOLD
        || !right && point.x > source.origin.x + WARP_EDGE_THRESHOLD
    {
        return None;
    }
    let target = *screens.get(if right {
        index.checked_add(1)?
    } else {
        index.checked_sub(1)?
    })?;
    // Keep the same distance from the top; a shorter target has no crossing below its bottom.
    let y = target.origin.y + point.y - source.origin.y;
    if y < target.origin.y || y >= target.origin.y + target.size.height {
        return None;
    }
    // Inset the landing point so a following reverse movement cannot immediately warp back.
    let inset = WARP_LANDING_INSET.min((target.size.width / 2.0).max(0.0));
    Some(CGPoint::new(
        if right {
            target.origin.x + inset
        } else {
            target.origin.x + target.size.width - inset
        },
        y,
    ))
}

fn interval_in_ticks(nanoseconds: u64, numer: u32, denom: u32) -> u64 {
    (nanoseconds * u64::from(denom)).div_ceil(u64::from(numer)).max(1)
}

fn build_event_mask(
    key_down_enabled: bool,
    flags_enabled: bool,
    mouse_move_enabled: bool,
    buttons_enabled: bool,
    key_up_enabled: bool,
) -> CGEventMask {
    let mut mask = (1u64 << CGEventType::LeftMouseUp.0) | (1u64 << CGEventType::RightMouseUp.0);
    if buttons_enabled {
        for ty in [CGEventType::LeftMouseDown, CGEventType::RightMouseDown] {
            mask |= 1u64 << ty.0;
        }
    }
    if key_up_enabled {
        mask |= 1u64 << CGEventType::KeyUp.0;
    }
    if mouse_move_enabled {
        mask |= 1u64 << CGEventType::MouseMoved.0;
    }
    if key_down_enabled {
        mask |= 1u64 << CGEventType::KeyDown.0;
    }
    if flags_enabled {
        mask |= 1u64 << CGEventType::FlagsChanged.0;
    }
    mask
}

/// Map `cursor` from its spot in `from` to the same spot in `to`, or `to`'s
/// center when the cursor is not inside `from`.
fn relative_point(cursor: Option<CGPoint>, from: Option<CGRect>, to: CGRect) -> CGPoint {
    use crate::sys::geometry::CGRectExt;
    match (cursor, from) {
        (Some(p), Some(from))
            if from.size.width > 0. && from.size.height > 0. && from.contains(p) =>
        {
            CGPoint::new(
                to.origin.x + (p.x - from.origin.x) / from.size.width * to.size.width,
                to.origin.y + (p.y - from.origin.y) / from.size.height * to.size.height,
            )
        }
        _ => to.mid(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relative_warp_keeps_cursor_spot_or_centers() {
        use objc2_core_foundation::CGSize;
        let from = CGRect::new(CGPoint::new(100., 100.), CGSize::new(200., 100.));
        let to = CGRect::new(CGPoint::new(1000., 0.), CGSize::new(800., 600.));
        let inside = Some(CGPoint::new(150., 175.));
        assert_eq!(relative_point(inside, Some(from), to), CGPoint::new(1200., 450.));
        assert_eq!(relative_point(Some(CGPoint::ZERO), Some(from), to), to.mid());
        assert_eq!(relative_point(inside, None, to), to.mid());
        assert_eq!(relative_point(None, Some(from), to), to.mid());
    }

    #[test]
    fn native_hold_timeout_does_not_reject_a_slow_physical_stroke() {
        let (input, _, _) = input();
        *input.gesture_control.ownership_guard() = gesture::Ownership {
            session: 1,
            owner: gesture::Owner::Undecided,
            consume: true,
            touching: true,
            dock_owner: None,
        };
        let event = |phase| {
            let event = CGEvent::new_scroll_wheel_event2(
                None,
                objc2_core_graphics::CGScrollEventUnit::Pixel,
                2,
                0,
                0,
                0,
            )
            .unwrap();
            CGEvent::set_integer_value_field(
                Some(&event),
                CGEventField::ScrollWheelEventScrollPhase,
                phase,
            );
            event
        };
        assert!(!input.native_gesture_forward(CGEventType::ScrollWheel, &event(1), None));
        std::thread::sleep(Duration::from_millis(70));
        input.native_gesture_forward(CGEventType::ScrollWheel, &event(2), None);
        assert_eq!(
            input.gesture_control.ownership_guard().owner,
            gesture::Owner::Undecided,
            "native delivery timeout must not impose a minimum recognition speed"
        );
        input.gesture_control.ownership_guard().owner = gesture::Owner::Rift;
        assert!(!input.native_gesture_forward(CGEventType::ScrollWheel, &event(2), None));
    }

    #[test]
    fn horizontal_warp_geometry() {
        let rect =
            |x, y, w, h| CGRect::new(CGPoint::new(x, y), objc2_core_foundation::CGSize::new(w, h));
        let top = rect(100.0, 0.0, 100.0, 100.0);
        let middle = rect(-50.0, 100.0, 80.0, 70.0);
        let bottom = rect(300.0, 170.0, 100.0, 100.0);
        let mut screens = vec![bottom, top, middle];
        sort_warp_screens(&mut screens, Some(HorizontalMouseWarp::TopToBottom));
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(198.0, 20.0), 1),
            Some(CGPoint::new(-44.0, 120.0))
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(-49.0, 120.0), -1),
            Some(CGPoint::new(194.0, 20.0))
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(101.0, 20.0), -1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(398.0, 190.0), 1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(101.0, 20.0), 1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(198.0, 20.0), -1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(198.0, 90.0), 1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(-49.0, 120.0), 1),
            None
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(28.0, 120.0), 1),
            Some(CGPoint::new(306.0, 190.0))
        );
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(-44.0, 120.0), -1),
            None
        );
        sort_warp_screens(&mut screens, Some(HorizontalMouseWarp::BottomToTop));
        assert_eq!(
            horizontal_warp_target(&screens, CGPoint::new(398.0, 190.0), 1),
            Some(CGPoint::new(-44.0, 120.0))
        );
    }

    #[test]
    fn horizontal_warp_shared_boundary_belongs_to_lower_display() {
        let top = CGRect::new(
            CGPoint::new(0.0, 0.0),
            objc2_core_foundation::CGSize::new(100.0, 900.0),
        );
        let bottom = CGRect::new(CGPoint::new(0.0, 900.0), top.size);
        assert_eq!(
            horizontal_warp_target(&[top, bottom], CGPoint::new(0.0, 900.0), -1),
            Some(CGPoint::new(94.0, 0.0))
        );
        assert_eq!(
            horizontal_warp_target(&[bottom, top], CGPoint::new(99.0, 900.0), 1),
            Some(CGPoint::new(6.0, 0.0))
        );
        assert_eq!(
            horizontal_warp_target(&[top, bottom], CGPoint::new(100.0, 900.0), -1),
            None
        );
    }

    #[test]
    fn disabled_horizontal_warp_does_not_borrow_state_or_screens() {
        let (input, _, _) = input();
        let event = CGEvent::new(None).unwrap();
        let _state = input.state.borrow_mut();
        let _screens = input.warp_screens.borrow_mut();
        assert_eq!(input.maybe_horizontal_mouse_warp(&event), None);
    }

    #[test]
    fn hid_mouse_throttle_uses_mach_ticks_instead_of_nanoseconds() {
        let (input, _, _) = input();
        // This Apple Silicon timebase is 125/3 ns per tick. Sixteen milliseconds
        // is 384,000 ticks; interpreting nanoseconds as ticks would delay FFM.
        let interval = interval_in_ticks(MOUSE_MOVE_MIN_INTERVAL_NS_NORMAL, 125, 3);
        assert_eq!(interval, 384_000);
        assert_eq!(
            interval_in_ticks(MOUSE_MOVE_MIN_INTERVAL_NS_LOW_POWER, 125, 3),
            768_000
        );
        assert_eq!(
            interval_in_ticks(MOUSE_MOVE_MIN_INTERVAL_NS_NORMAL, 1, 1),
            16_000_000
        );
        input.mouse_move_min_interval_ticks.set(interval);
        let event = CGEvent::new_mouse_event(
            None,
            CGEventType::MouseMoved,
            CGPoint::new(20.0, 30.0),
            objc2_core_graphics::CGMouseButton::Left,
        )
        .unwrap();
        let start = 1_000_000_000;
        CGEvent::set_timestamp(Some(&event), start);
        assert_eq!(input.admit_mouse_move(&event), Some(CGPoint::new(20.0, 30.0)));
        CGEvent::set_timestamp(Some(&event), start + interval - 1);
        assert!(input.admit_mouse_move(&event).is_none());
        // Moving elsewhere does not bypass the time-based sample gate.
        CGEvent::set_location(Some(&event), CGPoint::new(150.0, 30.0));
        assert!(input.admit_mouse_move(&event).is_none());
        CGEvent::set_timestamp(Some(&event), start + interval);
        assert_eq!(input.admit_mouse_move(&event), Some(CGPoint::new(150.0, 30.0)));
        // An older timestamp (e.g. switching event sources) resets the gate
        // rather than rejecting hardware input until the old clock catches up.
        CGEvent::set_timestamp(Some(&event), start - interval);
        assert!(input.admit_mouse_move(&event).is_some());
        CGEvent::set_timestamp(Some(&event), start - 1);
        assert!(input.admit_mouse_move(&event).is_none());
        CGEvent::set_timestamp(Some(&event), start);
        assert!(input.admit_mouse_move(&event).is_some());
    }

    #[test]
    fn overview_passes_sampled_and_skipped_mouse_motion_to_cursor() {
        let (input, mut wm_rx, mut native_rx) = input();
        let (tx, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(tx);
        input.mission_control_active.set(true);
        input.mouse_move_min_interval_ticks.set(100);
        let (recovery_tx, _) = tokio::sync::mpsc::unbounded_channel();
        let mut ctx = CallbackCtx {
            this: &input,
            recovery_tx,
            tap_generation: 0,
        };
        let event = CGEvent::new(None).unwrap();
        CGEvent::set_type(Some(&event), CGEventType::MouseMoved);
        CGEvent::set_timestamp(Some(&event), 1000);
        CGEvent::set_location(Some(&event), CGPoint::new(30.0, 40.0));
        let event_ptr = core::ptr::NonNull::from(&*event);
        let context = (&mut ctx as *mut CallbackCtx).cast();
        let result = unsafe {
            input_callback(
                core::ptr::null_mut(),
                CGEventType::MouseMoved,
                event_ptr,
                context,
            )
        };
        assert_eq!(result, event_ptr.as_ptr());
        assert!(matches!(
            rx.try_recv().unwrap().1,
            super::super::mission_control::Event::Input(
                super::super::mission_control::Input::Move(_)
            )
        ));
        CGEvent::set_timestamp(Some(&event), 1001);
        let result = unsafe {
            input_callback(
                core::ptr::null_mut(),
                CGEventType::MouseMoved,
                event_ptr,
                context,
            )
        };
        assert_eq!(result, event_ptr.as_ptr());
        assert!(rx.try_recv().is_err());
        assert!(wm_rx.try_recv().is_err());
        assert!(native_rx.try_recv().is_err());
    }

    #[test]
    fn overview_pointer_sequence_never_enters_native_drag_path() {
        let (input, mut wm_rx, mut native_rx) = input();
        let (tx, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(tx);
        input.mission_control_active.set(true);
        let event = CGEvent::new(None).unwrap();
        CGEvent::set_location(Some(&event), CGPoint::new(30.0, 40.0));
        for ty in [
            CGEventType::LeftMouseDown,
            CGEventType::LeftMouseDragged,
            CGEventType::LeftMouseUp,
        ] {
            assert_eq!(
                input.on_event(ty, &event, None),
                ty == CGEventType::LeftMouseDragged
            );
            if ty == CGEventType::LeftMouseDragged {
                assert_eq!(CGEvent::r#type(Some(&event)), CGEventType::MouseMoved);
            }
        }
        assert!(matches!(
            rx.try_recv().unwrap().1,
            super::super::mission_control::Event::Input(
                super::super::mission_control::Input::PointerDown(_)
            )
        ));
        assert!(matches!(
            rx.try_recv().unwrap().1,
            super::super::mission_control::Event::Input(
                super::super::mission_control::Input::PointerDrag(_)
            )
        ));
        assert!(matches!(
            rx.try_recv().unwrap().1,
            super::super::mission_control::Event::Input(
                super::super::mission_control::Input::PointerUp(_)
            )
        ));
        assert!(rx.try_recv().is_err());
        assert!(native_rx.try_recv().is_err());
        assert!(wm_rx.try_recv().is_err());
    }

    #[test]
    fn overview_right_drag_pans_without_native_drag() {
        let (input, mut wm_rx, mut native_rx) = input();
        let (tx, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(tx);
        input.mission_control_active.set(true);
        let event = CGEvent::new_mouse_event(
            None,
            CGEventType::RightMouseDragged,
            CGPoint::new(30.0, 40.0),
            objc2_core_graphics::CGMouseButton::Right,
        )
        .unwrap();
        CGEvent::set_location(Some(&event), CGPoint::new(30.0, 40.0));
        CGEvent::set_integer_value_field(Some(&event), CGEventField::MouseEventDeltaX, 25);
        for ty in [
            CGEventType::RightMouseDown,
            CGEventType::RightMouseDragged,
            CGEventType::RightMouseUp,
        ] {
            if ty != CGEventType::RightMouseDown {
                CGEvent::set_location(Some(&event), CGPoint::new(1200., 40.));
            }
            assert_eq!(
                input.on_event(ty, &event, None),
                ty == CGEventType::RightMouseDragged
            );
            if ty == CGEventType::RightMouseDragged {
                assert_eq!(CGEvent::r#type(Some(&event)), CGEventType::MouseMoved);
            }
        }
        use super::super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
        for expected in [0, 1, 2] {
            let OverviewEvent::Input(input) = rx.try_recv().unwrap().1 else {
                panic!("pan input");
            };
            let point = match (expected, input) {
                (0, OverviewInput::BeginPan(p))
                | (1, OverviewInput::Pan(p))
                | (2, OverviewInput::EndPan(p)) => p,
                other => panic!("pan lost its native phase: {other:?}"),
            };
            // Native pointer position, rather than the unrelated raw device delta.
            assert_eq!(point, CGPoint::new(if expected == 0 { 30. } else { 1200. }, 40.));
        }
        // Releasing outside the host ends capture; subsequent scrolling belongs to that desktop.
        assert!(input.on_event(CGEventType::ScrollWheel, &event, None));
        assert!(rx.try_recv().is_err());
        assert!(native_rx.try_recv().is_err());
        assert!(wm_rx.try_recv().is_err());
    }

    #[test]
    fn shift_wheel_pans_strip_without_changing_workspace_axis() {
        let (input, _, _) = input();
        let (tx, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(tx);
        input.mission_control_active.set(true);
        let event = CGEvent::new_scroll_wheel_event2(
            None,
            objc2_core_graphics::CGScrollEventUnit::Pixel,
            2,
            -60,
            0,
            0,
        )
        .unwrap();
        CGEvent::set_location(Some(&event), CGPoint::new(30., 40.));
        CGEvent::set_flags(Some(&event), CGEventFlags::MaskShift);
        assert!(!input.on_event(CGEventType::ScrollWheel, &event, None));
        assert!(
            matches!(rx.try_recv().unwrap().1, super::super::mission_control::Event::Input(super::super::mission_control::Input::Scroll { delta, .. }) if delta == CGPoint::new(-60.0, 0.0))
        );
        assert_eq!(
            overview_scroll_delta(CGPoint::new(-30.0, 0.0), CGEventFlags::MaskShift),
            CGPoint::new(-30.0, 0.0)
        );
        assert_eq!(
            overview_scroll_delta(CGPoint::new(0.0, -60.0), CGEventFlags::empty()),
            CGPoint::new(0.0, -60.0)
        );
    }

    #[test]
    fn overview_consumes_scroll_and_routes_point_deltas() {
        let (input, _, _) = input();
        let (tx, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(tx);
        input.mission_control_active.set(true);
        let event = CGEvent::new_scroll_wheel_event2(
            None,
            objc2_core_graphics::CGScrollEventUnit::Pixel,
            2,
            -60,
            12,
            0,
        )
        .unwrap();
        CGEvent::set_location(Some(&event), CGPoint::new(30.0, 40.0));
        assert!(!input.on_event(CGEventType::ScrollWheel, &event, None));
        let (
            _,
            super::super::mission_control::Event::Input(
                super::super::mission_control::Input::Scroll { point, delta },
            ),
        ) = rx.try_recv().unwrap()
        else {
            panic!("expected Overview scroll")
        };
        assert_eq!(point, CGPoint::new(30.0, 40.0));
        assert_eq!(delta, CGPoint::new(12.0, -60.0));
        for flags in [CGEventFlags::MaskCommand, CGEventFlags::MaskControl] {
            CGEvent::set_flags(Some(&event), flags);
            assert!(!input.on_event(CGEventType::ScrollWheel, &event, None));
            assert!(
                matches!(rx.try_recv().unwrap().1,super::super::mission_control::Event::Input(super::super::mission_control::Input::Zoom{point,delta}) if point==CGPoint::new(30.,40.) && delta==CGPoint::new(12.,-60.))
            );
        }
        CGEvent::set_flags(Some(&event), CGEventFlags::empty());
        input.mission_control_active.set(false);
        assert!(input.on_event(CGEventType::ScrollWheel, &event, None));
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn absent_overview_sender_safely_ignores_commands() {
        let (input, _, _) = input();
        input.mission_control_tx.borrow_mut().take();
        input.send_overview(super::super::mission_control::Event::ShowAll);
        assert!(!input.mission_control_active.get());
    }

    #[test]
    fn input_runs_on_cf_run_loop_without_a_tokio_runtime() {
        let (input, _, _) = input();
        // The closed request channel makes the actor exit after polling select.
        // Even disabled select branches used to construct a Tokio sleep here.
        crate::sys::executor::Executor::run(input.run());
    }

    fn input() -> (Input, actor::Receiver<WmEvent>, actor::Receiver<Event>) {
        let (events_tx, events_rx) = actor::channel();
        let (_, requests_rx) = actor::channel();
        let (wm_tx, wm_rx) = actor::channel();
        let (mc_tx, _) = actor::channel();
        let mut config = Config::default();
        config.settings.gestures.enabled = false;
        config.settings.layout.scrolling.gestures.enabled = false;
        config.settings.focus_follows_mouse = false;
        config.settings.focus_follows_mouse_disable_hotkey = None;
        config.settings.mouse_hides_on_focus = false;
        let input = Input::new(
            config,
            events_tx,
            requests_rx,
            wm_tx,
            Some(mc_tx),
            Arc::default(),
        );
        input.mission_control_bounds.borrow_mut().push(CGRect::new(
            CGPoint::ZERO,
            objc2_core_foundation::CGSize::new(1000., 1000.),
        ));
        (input, wm_rx, events_rx)
    }

    /// Upstream's mask test, retargeted: the fork's tap asks for both buttons'
    /// presses whatever is configured (they feed the button state) and for
    /// the drags whenever it processes the mouse (DR-24), where upstream's
    /// asked for presses only for its own drag features.
    #[test]
    fn mask_tracks_mouse_feature_enablement() {
        let (input, _, _) = input();
        assert!(input.hotkeys.borrow().is_empty());
        let keyboard_mask = 1u64 << CGEventType::KeyDown.0;
        let button_mask = (1u64 << CGEventType::LeftMouseDown.0)
            | (1u64 << CGEventType::LeftMouseUp.0)
            | (1u64 << CGEventType::RightMouseDown.0)
            | (1u64 << CGEventType::RightMouseUp.0);
        let native_drag_mask = 1u64 << CGEventType::LeftMouseDragged.0;
        let drag_mask = native_drag_mask | (1u64 << CGEventType::RightMouseDragged.0);
        assert_eq!(
            input.desired_event_mask(),
            keyboard_mask | button_mask | native_drag_mask
        );
        input.state.borrow_mut().mouse_features_enabled = false;
        input.state.borrow_mut().event_processing_enabled = true;
        assert_eq!(
            input.desired_event_mask(),
            button_mask | drag_mask | keyboard_mask
        );
        input.state.borrow_mut().focus_follows_mouse_config_enabled = true;
        assert_eq!(
            input.desired_event_mask(),
            button_mask | drag_mask | keyboard_mask | (1u64 << CGEventType::MouseMoved.0)
        );
        // The left-button move is off by default in this fork (its modifier
        // drags are `[settings.mouse]`), so both buttons are asked for here.
        input.state.borrow_mut().mouse_settings.action1 = MouseAction::Move;
        input.state.borrow_mut().mouse_settings.action2 = MouseAction::Move;
        input.state.borrow_mut().mouse_features_enabled = true;
        let mouse_mask = input.desired_event_mask();
        assert_ne!(mouse_mask & (1u64 << CGEventType::LeftMouseDown.0), 0);
        assert_ne!(mouse_mask & (1u64 << CGEventType::RightMouseDown.0), 0);
        assert_ne!(mouse_mask & (1u64 << CGEventType::LeftMouseDragged.0), 0);
        assert_ne!(mouse_mask & (1u64 << CGEventType::RightMouseDragged.0), 0);
        // Upstream dropped the right button's press and drag here; the fork
        // keeps both, which the button state and the fork's gestures need.
        input.state.borrow_mut().mouse_settings.action2 = MouseAction::None;
        let left_only_mask = input.desired_event_mask();
        assert_eq!(left_only_mask, mouse_mask);
        input.state.borrow_mut().focus_follows_mouse_config_enabled = false;
        input.state.borrow_mut().mouse_features_enabled = false;
        input.mission_control_active.set(true);
        let mask = input.desired_event_mask();
        assert_ne!(mask & (1u64 << CGEventType::ScrollWheel.0), 0);
        assert_ne!(mask & (1u64 << CGEventType::KeyDown.0), 0);
        assert_eq!(mask & (1u64 << CGEventType::KeyUp.0), 0);
        assert_ne!(mask & (1u64 << CGEventType::RightMouseDown.0), 0);
        assert_ne!(mask & (1u64 << CGEventType::LeftMouseDragged.0), 0);
        input.mission_control_active.set(false);
        *input.disable_hotkey.borrow_mut() = Some(Hotkey::new(Modifiers::empty(), KeyCode::KeyA));
        assert_ne!(input.desired_event_mask() & (1u64 << CGEventType::KeyUp.0), 0);
        *input.disable_hotkey.borrow_mut() =
            Some(Hotkey::new(Modifiers::empty(), KeyCode::ShiftLeft));
        assert_eq!(input.desired_event_mask() & (1u64 << CGEventType::KeyUp.0), 0);
    }

    #[test]
    fn hotkey_maps_are_deferred_until_app_events_are_registered() {
        std::thread::spawn(|| {
            let (input, _, _) = input();
            assert!(!input.hotkeys_active.get());
            assert!(input.hotkeys.borrow().is_empty());

            input.hotkeys_active.set(true);
            input.rebuild_binding_maps();

            assert!(!input.hotkeys.borrow().is_empty());
            let key_mask = (1u64 << CGEventType::KeyDown.0) | (1u64 << CGEventType::FlagsChanged.0);
            assert_eq!(input.desired_event_mask() & key_mask, key_mask);
        })
        .join()
        .unwrap();
    }

    #[test]
    fn overview_hotkey_release_activates_once_after_all_keys_and_open_acknowledgement() {
        use super::super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
        for enabled in [false, true] {
            for release_before_open in [false, true] {
                for modifiers_first in [false, true] {
                    for modified in [false, true] {
                        let mut config = Config::default();
                        config.settings.ui.mission_control.activate_on_hotkey_release = enabled;
                        config.settings.gestures.enabled = false;
                        config.settings.layout.scrolling.gestures.enabled = false;
                        config.settings.focus_follows_mouse = false;
                        config.settings.focus_follows_mouse_disable_hotkey = None;
                        config.settings.mouse_hides_on_focus = false;
                        let (events, _) = actor::channel();
                        let (_, requests) = actor::channel();
                        let (wm, mut wm_rx) = actor::channel();
                        let (overview, mut overview_rx) = actor::channel();
                        config.binding_mode_specs = vec![("default".into(), vec![(
                            if modified {
                                "Alt + Ctrl + A".into()
                            } else {
                                "A".into()
                            },
                            WmCommand::Wm(wm_controller::WmCmd::ShowMissionControlAll),
                        )])];
                        let input = Input::new(
                            config,
                            events,
                            requests,
                            wm,
                            Some(overview),
                            Arc::default(),
                        );
                        input.hotkeys_active.set(true);
                        input.rebuild_binding_maps();
                        assert_eq!(
                            input.desired_event_mask() & (1u64 << CGEventType::KeyUp.0) != 0,
                            enabled
                        );
                        let flags = if modified {
                            CGEventFlags::MaskAlternate | CGEventFlags::MaskControl
                        } else {
                            CGEventFlags::empty()
                        };
                        let key = CGEvent::new_keyboard_event(None, 0, true).unwrap();
                        CGEvent::set_flags(Some(&key), flags);
                        assert!(!input.on_event(CGEventType::KeyDown, &key, None));
                        assert!(matches!(
                            wm_rx.try_recv().unwrap().1,
                            WmEvent::Command(WmCommand::Wm(
                                wm_controller::WmCmd::ShowMissionControlAll
                            ))
                        ));
                        assert!(overview_rx.try_recv().is_err());
                        let (recovery, _) = tokio::sync::mpsc::unbounded_channel();
                        if !release_before_open {
                            input.on_request(
                                Request::SetMissionControlActive(true, Vec::new()),
                                &recovery,
                            );
                        }
                        // Caps Lock is not a held modifier and must not prevent activation.
                        let caps = CGEventFlags::MaskAlphaShift;
                        let modifier = CGEvent::new_keyboard_event(None, 58, false).unwrap();
                        if modified && modifiers_first {
                            CGEvent::set_flags(Some(&modifier), CGEventFlags::MaskControl | caps);
                            input.on_event(CGEventType::FlagsChanged, &modifier, None);
                            assert!(overview_rx.try_recv().is_err());
                            CGEvent::set_flags(Some(&modifier), caps);
                            input.on_event(CGEventType::FlagsChanged, &modifier, None);
                            assert!(overview_rx.try_recv().is_err());
                        }
                        CGEvent::set_flags(
                            Some(&key),
                            if modified && !modifiers_first {
                                flags | caps
                            } else {
                                caps
                            },
                        );
                        input.on_event(CGEventType::KeyUp, &key, None);
                        if modified && !modifiers_first {
                            assert!(overview_rx.try_recv().is_err());
                            CGEvent::set_flags(Some(&modifier), CGEventFlags::MaskControl | caps);
                            input.on_event(CGEventType::FlagsChanged, &modifier, None);
                            assert!(overview_rx.try_recv().is_err());
                            CGEvent::set_flags(Some(&modifier), caps);
                            input.on_event(CGEventType::FlagsChanged, &modifier, None);
                        }
                        if release_before_open {
                            assert!(overview_rx.try_recv().is_err());
                            input.on_request(
                                Request::SetMissionControlActive(true, Vec::new()),
                                &recovery,
                            );
                        }
                        if enabled {
                            assert!(matches!(
                                overview_rx
                                    .try_recv()
                                    .expect("released overview hotkey must activate its selection")
                                    .1,
                                OverviewEvent::Input(OverviewInput::Activate)
                            ));
                        }
                        assert!(overview_rx.try_recv().is_err());
                        input.on_event(CGEventType::KeyUp, &key, None);
                        input.on_event(CGEventType::FlagsChanged, &modifier, None);
                        assert!(
                            overview_rx.try_recv().is_err(),
                            "activation must happen at most once"
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn overview_shortcuts_override_global_bindings_only_while_open() {
        use super::super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
        let (input, mut wm_rx, _) = input();
        let (overview, mut rx) = actor::channel();
        *input.mission_control_tx.borrow_mut() = Some(overview);
        let (recovery, _) = tokio::sync::mpsc::unbounded_channel();
        let config = |enabled, keymap: &str| {
            Config::parse(&format!(
                "[keys]\nF2 = \"show_mission_control_all\"\n[settings.ui.mission_control]\nenabled = {enabled}\n{keymap}"
            )).unwrap()
        };
        let section = "[settings.ui.mission_control.keys]\n";
        let initial = config(true, &format!("{section}F2 = \"fit_workspace\""));
        let overview_settings = initial.settings.ui.mission_control.clone();
        input.on_request(Request::ConfigUpdated(initial), &recovery);
        input.on_request(Request::EnableHotkeys, &recovery);
        let key = |code| {
            let event = CGEvent::new_keyboard_event(None, code, true).unwrap();
            input.on_event(CGEventType::KeyDown, &event, None)
        };
        let global = |event| {
            assert!(matches!(
                event,
                WmEvent::Command(WmCommand::Wm(wm_controller::WmCmd::ShowMissionControlAll))
            ))
        };
        assert!(!key(120));
        global(wm_rx.try_recv().unwrap().1);
        assert!(rx.try_recv().is_err());

        input.on_request(Request::SetMissionControlActive(true, vec![]), &recovery);
        input.on_request(Request::KeyboardLayoutChanged(overview_settings), &recovery);
        assert!(!key(120));
        assert!(matches!(
            rx.try_recv().unwrap().1,
            OverviewEvent::Input(OverviewInput::FitWorkspace)
        ));
        assert!(wm_rx.try_recv().is_err());

        input.on_request(
            Request::ConfigUpdated(config(true, &format!("{section}F3 = \"fit_all_workspaces\""))),
            &recovery,
        );
        assert!(!key(99));
        assert!(matches!(
            rx.try_recv().unwrap().1,
            OverviewEvent::Input(OverviewInput::FitAllWorkspaces)
        ));
        assert!(!key(120));
        global(wm_rx.try_recv().unwrap().1);
        assert!(rx.try_recv().is_err());

        input.on_request(Request::ConfigUpdated(config(true, section)), &recovery);
        assert!(key(99));
        assert!(key(24), "an empty map disables the former built-in zoom key");
        assert!(rx.try_recv().is_err());

        input.on_request(
            Request::ConfigUpdated(config(false, &format!("{section}F3 = \"fit_all_workspaces\""))),
            &recovery,
        );
        assert!(key(99));
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn configured_overview_actions_use_selected_mode_without_desktop_dispatch() {
        use super::super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
        use crate::common::config::WorkspaceSelector;
        use crate::layout_engine::{Direction, LayoutCommand};
        let commands = [
            WmCommand::ReactorCommand(super::super::reactor::Command::Layout(
                LayoutCommand::MoveFocus(Direction::Left),
            )),
            WmCommand::ReactorCommand(super::super::reactor::Command::Layout(
                LayoutCommand::MoveNode(Direction::Right),
            )),
            WmCommand::Wm(wm_controller::WmCmd::MoveWindowToWorkspace(
                WorkspaceSelector::Index(1),
            )),
            WmCommand::Wm(wm_controller::WmCmd::SwitchToWorkspace(
                WorkspaceSelector::Index(1),
            )),
        ];
        for (index, command) in commands.into_iter().enumerate() {
            let (input, mut wm_rx, mut events_rx) = input();
            let (overview, mut rx) = actor::channel();
            *input.mission_control_tx.borrow_mut() = Some(overview);
            input.mission_control_active.set(true);
            input.hotkeys_active.set(true);
            input.active_mode.set(1);
            *input.hotkeys.borrow_mut() = vec![
                HashMap::default(),
                HashMap::from_iter([(Hotkey::new(Modifiers::ALT_LEFT, KeyCode::KeyA), vec![
                    command,
                ])]),
            ];
            let key = CGEvent::new_keyboard_event(None, 0, true).unwrap();
            CGEvent::set_flags(Some(&key), CGEventFlags::MaskAlternate);
            assert!(!input.on_event(CGEventType::KeyDown, &key, None));
            match (index, rx.try_recv().unwrap().1) {
                (0, OverviewEvent::Input(OverviewInput::Left))
                | (1, OverviewEvent::Input(OverviewInput::MoveNode(Direction::Right)))
                | (
                    2,
                    OverviewEvent::Input(OverviewInput::MoveToWorkspace(
                        WorkspaceSelector::Index(1),
                        false,
                    )),
                )
                | (
                    3,
                    OverviewEvent::Input(OverviewInput::SwitchWorkspace(WorkspaceSelector::Index(
                        1,
                    ))),
                ) => {}
                unexpected => panic!("unexpected overview action: {unexpected:?}"),
            }
            assert!(wm_rx.try_recv().is_err());
            assert!(matches!(events_rx.try_recv().unwrap().1, Event::KeyboardInput));
            assert!(events_rx.try_recv().is_err());
        }
    }

    #[test]
    fn explicit_overview_actions_cancel_pending_hotkey_release_activation() {
        use super::super::mission_control::{Event as OverviewEvent, Input as OverviewInput};
        for (code, activate) in [(53, false), (36, true)] {
            let (input, _, _) = input();
            let (overview, mut rx) = actor::channel();
            *input.mission_control_tx.borrow_mut() = Some(overview);
            input.activate_on_hotkey_release.set(true);
            input.hotkeys_active.set(true);
            *input.hotkeys.borrow_mut() = vec![HashMap::from_iter([(
                Hotkey::new(Modifiers::ALT_LEFT, KeyCode::KeyA),
                vec![WmCommand::Wm(wm_controller::WmCmd::ShowMissionControlAll)],
            )])];
            let key = CGEvent::new_keyboard_event(None, 0, true).unwrap();
            CGEvent::set_flags(Some(&key), CGEventFlags::MaskAlternate);
            input.on_event(CGEventType::KeyDown, &key, None);
            input.mission_control_active.set(true);
            let action = CGEvent::new_keyboard_event(None, code, true).unwrap();
            CGEvent::set_flags(Some(&action), CGEventFlags::empty());
            input.on_event(CGEventType::KeyDown, &action, None);
            match rx.try_recv().unwrap().1 {
                OverviewEvent::Input(OverviewInput::Activate) => assert!(activate),
                OverviewEvent::Input(OverviewInput::Dismiss) => assert!(!activate),
                unexpected => panic!("unexpected overview action: {unexpected:?}"),
            }
            CGEvent::set_flags(Some(&key), CGEventFlags::empty());
            input.on_event(CGEventType::KeyUp, &key, None);
            assert!(
                rx.try_recv().is_err(),
                "releasing a cancelled opener must not activate again"
            );
        }
    }

    #[test]
    fn unbound_keyboard_input_releases_lifecycle_guard_without_consuming_keys() {
        let (input, mut wm_rx, mut events_rx) = input();
        assert!(input.hotkeys.borrow().is_empty());
        assert_ne!(input.desired_event_mask() & (1u64 << CGEventType::KeyDown.0), 0);
        let event = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        CGEvent::set_flags(Some(&event), CGEventFlags::empty());
        assert!(input.on_event(CGEventType::KeyDown, &event, None));
        assert!(matches!(events_rx.try_recv().unwrap().1, Event::KeyboardInput));
        assert!(events_rx.try_recv().is_err());
        assert!(wm_rx.try_recv().is_err());

        // Releases and Rift's own posted keys cannot release the wake guard.
        assert!(input.on_event(CGEventType::KeyUp, &event, None));
        CGEvent::set_integer_value_field(
            Some(&event),
            CGEventField::EventSourceUserData,
            0x5249_4654,
        );
        assert!(input.on_event(CGEventType::KeyDown, &event, None));
        assert!(events_rx.try_recv().is_err());
        assert!(wm_rx.try_recv().is_err());
    }

    #[test]
    fn hotkeys_suppress_repeats_but_do_not_intercept_rift_synthetic_keys() {
        let (input, mut wm_rx, _) = input();
        input.hotkeys_active.set(true);
        input.rebuild_binding_maps();
        input
            .hotkeys
            .borrow_mut()
            .get_mut(0)
            .unwrap()
            .insert(Hotkey::new(Modifiers::empty(), KeyCode::KeyA), vec![
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            ]);
        let event = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        CGEvent::set_flags(Some(&event), CGEventFlags::empty());
        assert!(!input.on_event(CGEventType::KeyDown, &event, None));
        assert!(wm_rx.try_recv().unwrap().0.is_none());
        CGEvent::set_integer_value_field(Some(&event), CGEventField::KeyboardEventAutorepeat, 1);
        assert!(!input.on_event(CGEventType::KeyDown, &event, None));
        assert!(wm_rx.try_recv().is_err());
        CGEvent::set_integer_value_field(
            Some(&event),
            CGEventField::EventSourceUserData,
            0x5249_4654,
        );
        assert!(input.on_event(CGEventType::KeyDown, &event, None));
        assert!(wm_rx.try_recv().is_err());
    }

    /// What the hotkeys-input harness pins from outside: a bound key pressed
    /// with another set of modifiers is the app's, and a binding pressed in
    /// the middle of a modifier drag still fires.
    #[test]
    fn a_binding_matches_its_modifiers_exactly_and_fires_during_a_drag() {
        let (input, mut wm_rx, _) = input();
        input.hotkeys_active.set(true);
        input.rebuild_binding_maps();
        input
            .hotkeys
            .borrow_mut()
            .get_mut(0)
            .unwrap()
            .insert(Hotkey::new(Modifiers::CONTROL_LEFT, KeyCode::KeyA), vec![
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            ]);
        let event = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        CGEvent::set_flags(Some(&event), CGEventFlags::MaskControl | CGEventFlags::MaskShift);
        assert!(
            input.on_event(CGEventType::KeyDown, &event, None),
            "Ctrl+Shift+A is not Ctrl+A"
        );
        assert!(wm_rx.try_recv().is_err());

        input.state.borrow_mut().captured_button = Some(crate::actor::drag::MouseButton::Left);
        let control = CGEvent::new_keyboard_event(None, 0x3B, true).unwrap();
        CGEvent::set_flags(Some(&control), CGEventFlags::MaskControl);
        input.on_event(CGEventType::FlagsChanged, &control, None);
        CGEvent::set_flags(Some(&event), CGEventFlags::MaskControl);
        assert!(!input.on_event(CGEventType::KeyDown, &event, None));
        assert!(wm_rx.try_recv().unwrap().0.is_none(), "fired mid-drag");
    }

    #[test]
    fn binding_mode_changes_notify_and_reload_resets_to_default() {
        let (input, _, mut events) = input();
        let specs = vec![("default".into(), vec![]), ("resize".into(), vec![])];
        input.install_binding_specs(specs.clone());
        assert!(events.try_recv().is_err());
        input.transition_binding_mode("resize");
        assert!(
            matches!(events.try_recv().unwrap().1, Event::BindingModeChanged { mode } if mode == "resize")
        );
        input.transition_binding_mode("resize");
        input.transition_binding_mode("missing");
        assert!(events.try_recv().is_err());
        input.install_binding_specs(specs);
        assert!(
            matches!(events.try_recv().unwrap().1, Event::BindingModeChanged { mode } if mode == "default")
        );
        assert!(events.try_recv().is_err());
    }

    #[test]
    fn active_mode_replacement_unbinds_default_keys_and_mode_switches_are_immediate() {
        let (input, mut wm_rx, _) = input();
        let config = Config::parse(
            r#"
                [settings]
                [keys]
                "A" = "reload_config"
                "B" = { binding_mode = "resize" }
                [binding_modes.resize]
                "Escape" = { binding_mode = "default" }
            "#,
        )
        .unwrap();
        input.install_binding_specs(config.binding_mode_specs);
        input.hotkeys_active.set(true);
        input.rebuild_binding_maps();

        let b = CGEvent::new_keyboard_event(None, 11, true).unwrap();
        assert!(!input.on_event(CGEventType::KeyDown, &b, None));
        assert_eq!(input.active_mode.get(), 1);

        let a = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        assert!(input.on_event(CGEventType::KeyDown, &a, None));
        assert!(wm_rx.try_recv().is_err());

        CGEvent::set_integer_value_field(Some(&b), CGEventField::KeyboardEventAutorepeat, 1);
        assert!(input.on_event(CGEventType::KeyDown, &b, None));
        assert_eq!(input.active_mode.get(), 1);

        let escape = CGEvent::new_keyboard_event(None, 53, true).unwrap();
        assert!(!input.on_event(CGEventType::KeyDown, &escape, None));
        assert_eq!(input.active_mode.get(), 0);

        assert!(!input.on_event(CGEventType::KeyDown, &a, None));
        assert!(matches!(
            wm_rx.try_recv().unwrap().1,
            WmEvent::Command(WmCommand::Wm(wm_controller::WmCmd::ReloadConfig))
        ));
        assert!(wm_rx.try_recv().is_err());
    }

    #[test]
    fn normal_command_after_binding_mode_transition_still_runs() {
        let (input, mut wm_rx, _) = input();
        input.install_binding_specs(vec![
            ("default".into(), vec![(
                "A".into(),
                WmCommand::Wm(wm_controller::WmCmd::BindingMode("other".into())),
            )]),
            ("other".into(), vec![]),
        ]);
        input.hotkeys_active.set(true);
        input.rebuild_binding_maps();
        input.hotkeys.borrow_mut()[0]
            .get_mut(&Hotkey::new(Modifiers::empty(), KeyCode::KeyA))
            .unwrap()
            .push(WmCommand::Wm(wm_controller::WmCmd::ReloadConfig));

        let a = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        assert!(!input.on_event(CGEventType::KeyDown, &a, None));
        assert_eq!(input.active_mode.get(), 1);
        assert!(matches!(
            wm_rx.try_recv().unwrap().1,
            WmEvent::Command(WmCommand::Wm(wm_controller::WmCmd::ReloadConfig))
        ));
    }

    #[test]
    fn layout_rebuild_preserves_active_mode_and_rebuilds_each_map() {
        let (input, _, _) = input();
        input.install_binding_specs(vec![
            ("default".into(), vec![(
                "Ctrl + A".into(),
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            )]),
            ("other".into(), vec![(
                "Ctrl + B".into(),
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            )]),
        ]);
        input.hotkeys_active.set(true);
        input.active_mode.set(1);
        input.rebuild_binding_maps();
        assert_eq!(input.active_mode.get(), 1);
        let maps = input.hotkeys.borrow();
        assert!(!maps[0].is_empty());
        assert!(!maps[1].is_empty());
    }

    #[test]
    fn generic_modifiers_expand_inside_each_mode_and_replacement_resets_to_default() {
        let (input, _, _) = input();
        let specs = vec![
            ("default".into(), vec![(
                "Ctrl + A".into(),
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            )]),
            ("other".into(), vec![(
                "Alt + B".into(),
                WmCommand::Wm(wm_controller::WmCmd::ReloadConfig),
            )]),
        ];
        input.install_binding_specs(specs.clone());
        input.hotkeys_active.set(true);
        input.rebuild_binding_maps();
        input.active_mode.set(1);
        input.install_binding_specs(specs);
        assert_eq!(input.active_mode.get(), 0);
        let maps = input.hotkeys.borrow();
        assert!(maps[0].keys().any(|key| {
            key.key_code == KeyCode::KeyA && !key.modifiers.has_generic_modifiers()
        }));
        assert!(maps[1].keys().any(|key| {
            key.key_code == KeyCode::KeyB && !key.modifiers.has_generic_modifiers()
        }));
    }

    #[test]
    fn releases_reach_reactor_with_drag_drop_disabled() {
        for enabled in [false, true] {
            for (event_type, cg_button, button) in [
                (
                    CGEventType::LeftMouseUp,
                    objc2_core_graphics::CGMouseButton::Left,
                    crate::actor::drag::MouseButton::Left,
                ),
                (
                    CGEventType::RightMouseUp,
                    objc2_core_graphics::CGMouseButton::Right,
                    crate::actor::drag::MouseButton::Right,
                ),
            ] {
                let (input, _, mut events_rx) = input();
                input.state.borrow_mut().mouse_features_enabled = enabled;
                // Native AX moves/resizes can acquire a drag during startup and
                // regardless of drag_drop.enabled.
                input.native_motion_active.store(true, Ordering::Release);
                assert_ne!(input.desired_event_mask() & (1u64 << event_type.0), 0);
                let event =
                    CGEvent::new_mouse_event(None, event_type, CGPoint::new(20.0, 30.0), cg_button)
                        .unwrap();
                assert!(input.on_event(event_type, &event, None));
                assert!(matches!(
                    events_rx.try_recv().unwrap().1,
                    Event::MouseUp(released) if released == button
                ));
            }
        }
    }

    #[test]
    fn non_owning_release_does_not_clear_the_captured_button() {
        let (input, _, mut events_rx) = input();
        {
            let mut state = input.state.borrow_mut();
            state.mouse_features_enabled = true;
            state.captured_button = Some(crate::actor::drag::MouseButton::Left);
        }
        let right_up = CGEvent::new_mouse_event(
            None,
            CGEventType::RightMouseUp,
            CGPoint::new(20.0, 30.0),
            objc2_core_graphics::CGMouseButton::Right,
        )
        .unwrap();
        assert!(input.on_event(CGEventType::RightMouseUp, &right_up, None));
        assert_eq!(
            input.state.borrow().captured_button,
            Some(crate::actor::drag::MouseButton::Left)
        );
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::MouseUp(crate::actor::drag::MouseButton::Right)
        ));
    }

    #[test]
    fn drag_motion_uses_rewritten_event_position() {
        for (event_type, button, cg_button) in [
            (
                CGEventType::LeftMouseDragged,
                crate::actor::drag::MouseButton::Left,
                objc2_core_graphics::CGMouseButton::Left,
            ),
            (
                CGEventType::RightMouseDragged,
                crate::actor::drag::MouseButton::Right,
                objc2_core_graphics::CGMouseButton::Right,
            ),
        ] {
            let (input, _, _) = input();
            input.state.borrow_mut().captured_button = Some(button);
            let event =
                CGEvent::new_mouse_event(None, event_type, CGPoint::new(99.0, 20.0), cg_button)
                    .unwrap();
            let target = CGPoint::new(6.0, 920.0);
            // Horizontal warping rewrites the event before the drag publisher sees it.
            CGEvent::set_location(Some(&event), target);
            assert!(!input.on_event(event_type, &event, None));
            assert_eq!(input.drag_motion_publisher.take_latest().unwrap().point, target);
        }
    }

    #[test]
    fn drag_motion_publishes_only_for_captured_or_native_drags() {
        let (input, _, mut events_rx) = input();
        let event = CGEvent::new_mouse_event(
            None,
            CGEventType::LeftMouseDragged,
            CGPoint::new(20.0, 30.0),
            objc2_core_graphics::CGMouseButton::Left,
        )
        .unwrap();
        assert!(input.on_event(CGEventType::LeftMouseDragged, &event, None));
        assert!(events_rx.try_recv().is_err());

        input.state.borrow_mut().captured_button = Some(crate::actor::drag::MouseButton::Left);
        assert!(!input.on_event(CGEventType::LeftMouseDragged, &event, None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::DragMotionPending(_)
        ));
        input.drag_motion_publisher.take_latest();

        input.state.borrow_mut().captured_button = None;
        input.native_motion_active.store(true, Ordering::Release);
        assert!(input.on_event(CGEventType::LeftMouseDragged, &event, None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::DragMotionPending(_)
        ));
    }

    /// DR-24's literals. With nothing configured the tap still sees KeyDown
    /// (the wake guard) and both buttons' presses and releases (the button
    /// state); once it processes the mouse it sees both drags too, whatever
    /// `drag_drop` says, because the fork's gestures are driven by them.
    #[test]
    fn mask_tracks_enabled_features_without_a_mouse_baseline() {
        let (input, _, _) = input();
        input.state.borrow_mut().mouse_features_enabled = false;
        assert_eq!(input.desired_event_mask(), 0x41E);
        input.state.borrow_mut().event_processing_enabled = true;
        assert_eq!(input.desired_event_mask(), 0x4DE);
        // Upstream's own drag features neither add nor take away a drag.
        input.state.borrow_mut().mouse_features_enabled = true;
        assert_eq!(input.desired_event_mask(), 0x4DE);
        // Nor do the fork's, each of which needs the whole press, drag and
        // release: with `drag_drop` off, every one of them alone still has
        // both buttons' drags.
        input.state.borrow_mut().mouse_features_enabled = false;
        for enable in [
            |mouse: &mut MouseSettings| mouse.edge_resize = true,
            |mouse: &mut MouseSettings| mouse.takeover_float_drags = true,
            |mouse: &mut MouseSettings| {
                mouse.modifier = Some(crate::common::config::MouseDragModifier(
                    crate::sys::hotkey::modifiers_from_str("Cmd + Alt").unwrap(),
                ));
                mouse.action2 = MouseDragAction::Resize;
            },
        ] {
            let mut mouse = MouseSettings::default();
            enable(&mut mouse);
            input.state.borrow_mut().mouse = mouse;
            assert_eq!(input.desired_event_mask() & 0xDE, 0xDE);
        }
    }

    fn configure_modifier_drags(input: &Input, modifier: Modifiers) {
        let mut state = input.state.borrow_mut();
        state.event_processing_enabled = true;
        state.mouse.modifier = Some(crate::common::config::MouseDragModifier(modifier));
        state.mouse.action1 = MouseDragAction::Move;
        state.mouse.action2 = MouseDragAction::Resize;
    }

    fn mouse_event(
        ty: CGEventType,
        at: CGPoint,
        flags: CGEventFlags,
        hint: Option<u32>,
    ) -> objc2_core_foundation::CFRetained<CGEvent> {
        let button = if matches!(
            ty,
            CGEventType::RightMouseDown
                | CGEventType::RightMouseDragged
                | CGEventType::RightMouseUp
        ) {
            objc2_core_graphics::CGMouseButton::Right
        } else {
            objc2_core_graphics::CGMouseButton::Left
        };
        let event = CGEvent::new_mouse_event(None, ty, at, button).unwrap();
        CGEvent::set_flags(Some(&event), flags);
        if let Some(wsid) = hint {
            CGEvent::set_integer_value_field(
                Some(&event),
                CGEventField::MouseEventWindowUnderMousePointer,
                wsid.into(),
            );
        }
        event
    }

    /// DR-15: the configured modifiers held exactly, no more and no fewer,
    /// claim the press, the drag and the release, so the app never sees half a
    /// click; anything else is the app's. The window is the one the press
    /// landed on, named once.
    #[test]
    fn a_modifier_drag_needs_its_modifiers_exactly_and_claims_the_whole_gesture() {
        let (input, _, mut events_rx) = input();
        // As the developer's config has it.
        configure_modifier_drags(
            &input,
            crate::sys::hotkey::modifiers_from_str("Cmd + Alt").unwrap(),
        );
        let at = CGPoint::new(200.0, 300.0);
        for flags in [
            CGEventFlags::MaskAlternate,
            CGEventFlags::MaskCommand,
            CGEventFlags::MaskCommand | CGEventFlags::MaskAlternate | CGEventFlags::MaskShift,
            CGEventFlags::MaskControl | CGEventFlags::MaskAlternate,
            CGEventFlags::empty(),
        ] {
            let down = mouse_event(CGEventType::RightMouseDown, at, flags, Some(42));
            assert!(
                input.on_event(CGEventType::RightMouseDown, &down, None),
                "{flags:?}"
            );
            assert!(events_rx.try_recv().is_err(), "{flags:?} started a drag");
            let up = mouse_event(CGEventType::RightMouseUp, at, flags, None);
            input.on_event(CGEventType::RightMouseUp, &up, None);
            while events_rx.try_recv().is_ok() {}
        }

        let flags = CGEventFlags::MaskCommand | CGEventFlags::MaskAlternate;
        let down = mouse_event(CGEventType::RightMouseDown, at, flags, Some(42));
        assert!(!input.on_event(CGEventType::RightMouseDown, &down, None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::ModifierMouseDown {
                button: crate::actor::drag::MouseButton::Right,
                action: MouseDragAction::Resize,
                window: Some(window),
                ..
            } if window == WindowServerId::new(42)
        ));
        let drag = mouse_event(CGEventType::RightMouseDragged, at, flags, None);
        assert!(!input.on_event(CGEventType::RightMouseDragged, &drag, None));
        let up = mouse_event(CGEventType::RightMouseUp, at, flags, None);
        assert!(!input.on_event(CGEventType::RightMouseUp, &up, None));
        let events: Vec<_> = std::iter::from_fn(|| events_rx.try_recv().ok()).collect();
        assert!(matches!(
            events.last().unwrap().1,
            Event::MouseUp(crate::actor::drag::MouseButton::Right)
        ));
        assert_eq!(input.state.borrow().captured_button, None);
    }

    /// DR-21, DR-22: a captured drag wakes the reactor at most once every
    /// `MODIFIER_DRAG_INTERVAL`, and a sample in between is kept, not lost;
    /// the release hands on the gesture's last position before the release
    /// itself, and wakes the reactor once for it.
    #[test]
    fn releases_only_wake_the_reactor_once_for_an_active_drag() {
        let (input, _, mut events_rx) = input();
        input.state.borrow_mut().captured_button = Some(crate::actor::drag::MouseButton::Left);
        let drag = |x: f64| {
            mouse_event(
                CGEventType::LeftMouseDragged,
                CGPoint::new(x, 10.0),
                CGEventFlags::empty(),
                None,
            )
        };

        assert!(!input.on_event(CGEventType::LeftMouseDragged, &drag(10.0), None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::DragMotionPending(_)
        ));
        // The reactor takes it, and the next sample comes inside the interval.
        assert_eq!(input.drag_motion_publisher.take_latest().unwrap().point.x, 10.0);
        input.captured_motion_woke.set(Some(std::time::Instant::now()));
        assert!(!input.on_event(CGEventType::LeftMouseDragged, &drag(20.0), None));
        assert!(events_rx.try_recv().is_err(), "paced, not woken");

        let up = mouse_event(
            CGEventType::LeftMouseUp,
            CGPoint::new(30.0, 10.0),
            CGEventFlags::empty(),
            None,
        );
        assert!(!input.on_event(CGEventType::LeftMouseUp, &up, None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::DragMotionPending(_)
        ));
        assert_eq!(input.drag_motion_publisher.take_latest().unwrap().point.x, 30.0);
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::MouseUp(crate::actor::drag::MouseButton::Left)
        ));
        assert!(events_rx.try_recv().is_err(), "one release, one wake");
    }

    /// DR-23: with `edge_resize`, a plain press within `edge_grab_px` of the
    /// boundary between two tiles is claimed as a resize of that edge; the
    /// middle of a tile and the outer rim are the app's.
    #[test]
    fn a_press_on_a_tile_boundary_is_grabbed_and_the_rest_is_left_to_the_app() {
        let (input, _, mut events_rx) = input();
        input.state.borrow_mut().event_processing_enabled = true;
        input.state.borrow_mut().mouse.edge_resize = true;
        let rect = |x: f64, w: f64| {
            CGRect::new(
                CGPoint::new(x, 0.0),
                objc2_core_foundation::CGSize::new(w, 900.0),
            )
        };
        *input.tile_frames.borrow_mut() =
            vec![(1, 7, rect(0.0, 716.0)), (2, 7, rect(724.0, 716.0))];
        let press = |x: f64| {
            let down = mouse_event(
                CGEventType::LeftMouseDown,
                CGPoint::new(x, 450.0),
                CGEventFlags::empty(),
                None,
            );
            input.on_event(CGEventType::LeftMouseDown, &down, None)
        };

        assert!(!press(720.0), "the gutter between the two is the boundary");
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::EdgeMouseDown { window, horizontal: Some(false), vertical: None, .. }
                if window == WindowServerId::new(1)
        ));
        input.state.borrow_mut().captured_button = None;
        for x in [360.0, 2.0, 1438.0, 740.0] {
            assert!(press(x), "a press at {x} is the app's");
            assert!(events_rx.try_recv().is_err());
        }
        input.state.borrow_mut().mouse.edge_resize = false;
        assert!(press(720.0), "and all of them with edge_resize off");
    }

    /// DR-13: with `takeover_float_drags`, a press on a float's grab strip is
    /// the app's until it travels past the click threshold; then rift claims
    /// the drag and moves the window from where the press was.
    #[test]
    fn a_float_strip_drag_is_taken_over_past_the_click_threshold() {
        let (input, _, mut events_rx) = input();
        input.state.borrow_mut().event_processing_enabled = true;
        input.state.borrow_mut().mouse.takeover_float_drags = true;
        let frame = CGRect::new(
            CGPoint::new(100.0, 100.0),
            objc2_core_foundation::CGSize::new(600.0, 400.0),
        );
        let wsid = WindowServerId::new(42);
        *input.float_strips.borrow_mut() = vec![(42, 7, frame)];
        window_server::set_live_frame_override(wsid, Some(frame));
        let down_at = CGPoint::new(300.0, 110.0);
        let down = mouse_event(
            CGEventType::LeftMouseDown,
            down_at,
            CGEventFlags::empty(),
            Some(42),
        );
        assert!(
            input.on_event(CGEventType::LeftMouseDown, &down, None),
            "a click so far"
        );
        window_server::set_live_frame_override(wsid, None);

        let drag = |dx: f64| {
            mouse_event(
                CGEventType::LeftMouseDragged,
                CGPoint::new(down_at.x + dx, down_at.y),
                CGEventFlags::empty(),
                None,
            )
        };
        assert!(input.on_event(CGEventType::LeftMouseDragged, &drag(5.0), None));
        assert!(events_rx.try_recv().is_err(), "short of the threshold");
        assert!(!input.on_event(CGEventType::LeftMouseDragged, &drag(20.0), None));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::ModifierMouseDown { action: MouseDragAction::Move, window: Some(window), point, .. }
                if window == wsid && point == down_at
        ));
        assert!(matches!(
            events_rx.try_recv().unwrap().1,
            Event::DragMotionPending(_)
        ));
        assert_eq!(
            input.state.borrow().captured_button,
            Some(crate::actor::drag::MouseButton::Left)
        );
    }

    /// The tap keeps the button state the reactor and the app actors read,
    /// for both buttons, with which button came up last (FO-11) and the end
    /// of any key press noted since the release before (IN-03).
    #[test]
    fn the_tap_feeds_the_button_state_for_both_buttons() {
        use crate::sys::event::MouseState;
        let (input, _, _) = input();
        event::set_mouse_state_override(None);
        event::set_last_mouse_up_was_left_override(None);
        event::set_key_pressed_since_mouse_up_override(None);
        let mouse = |ty: CGEventType, button: objc2_core_graphics::CGMouseButton| {
            let event =
                CGEvent::new_mouse_event(None, ty, CGPoint::new(20.0, 30.0), button).unwrap();
            input.on_event(ty, &event, None);
        };
        let (left, right) = (
            objc2_core_graphics::CGMouseButton::Left,
            objc2_core_graphics::CGMouseButton::Right,
        );

        mouse(CGEventType::RightMouseDown, right);
        assert_eq!(event::get_mouse_state(), Some(MouseState::Down));
        let key = CGEvent::new_keyboard_event(None, 0, true).unwrap();
        CGEvent::set_flags(Some(&key), CGEventFlags::empty());
        input.on_event(CGEventType::KeyDown, &key, None);
        assert!(event::key_pressed_since_mouse_up(), "a real key press is noted");
        mouse(CGEventType::RightMouseUp, right);
        assert_eq!(event::get_mouse_state(), Some(MouseState::Up));
        assert!(!event::last_mouse_up_was_left());
        assert!(!event::key_pressed_since_mouse_up(), "a release forgets it");

        mouse(CGEventType::LeftMouseDown, left);
        mouse(CGEventType::LeftMouseDragged, left);
        assert_eq!(event::get_mouse_state(), Some(MouseState::Down));
        mouse(CGEventType::LeftMouseUp, left);
        assert_eq!(event::get_mouse_state(), Some(MouseState::Up));
        assert!(event::last_mouse_up_was_left());
    }

    /// A release rift posted itself, to close a click under a float-strip
    /// takeover, is the app's, not the user's: it passes through and leaves
    /// the button down.
    #[test]
    fn rift_synthetic_mouse_events_pass_through_and_leave_the_button_state() {
        use crate::sys::event::MouseState;
        let (input, _, mut events_rx) = input();
        event::set_mouse_state_override(None);
        event::set_mouse_state(MouseState::Down);
        let up = CGEvent::new_mouse_event(
            None,
            CGEventType::LeftMouseUp,
            CGPoint::new(20.0, 30.0),
            objc2_core_graphics::CGMouseButton::Left,
        )
        .unwrap();
        CGEvent::set_integer_value_field(Some(&up), CGEventField::EventSourceUserData, 0x5249_4654);
        assert!(input.on_event(CGEventType::LeftMouseUp, &up, None));
        assert_eq!(event::get_mouse_state(), Some(MouseState::Down));
        assert!(events_rx.try_recv().is_err(), "the reactor hears no release");
        event::set_mouse_state(MouseState::Up);
    }

    #[test]
    fn tap_recovery_discards_cached_keys_and_uses_live_flags() {
        let mut state = State::default();
        state.pressed_keys.insert(KeyCode::ShiftLeft);
        state.pressed_keys.insert(KeyCode::KeyA);

        let live_flags = CGEventFlags::MaskShift | CGEventFlags::MaskCommand;
        state.reconcile_after_event_tap_reenabled(live_flags);

        assert!(state.pressed_keys.is_empty());
        assert_eq!(state.current_flags, live_flags);
    }
}

impl Input {
    fn native_gesture_forward(
        &self,
        ty: CGEventType,
        event: &CGEvent,
        proxy: Option<CGEventTapProxy>,
    ) -> bool {
        let mut filter = self.gesture_filter.borrow_mut();
        filter.forward(
            ty,
            event,
            || self.gesture_control.ownership_guard(),
            |held| {
                if let Some(proxy) = proxy {
                    // The proxy is valid only during this tap callback. Held events
                    // must reach downstream taps before the current event returns.
                    unsafe { CGEvent::tap_post_event(proxy, Some(held)) };
                } else {
                    CGEvent::post(CGTapLoc::SessionEventTap, Some(held));
                }
            },
        )
    }

    fn reset_gestures(&self) {
        self.gesture_control.reset(&self.events_tx);
        self.gesture_filter.borrow_mut().reset();
    }
}
