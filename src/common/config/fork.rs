//! The settings this fork has and upstream does not.
//!
//! They live apart from `types.rs` so that the next upstream sync conflicts in
//! the handful of field lines that hang them off upstream's structs, not in
//! the types themselves. None of them is in the settings UI (`#[setting(ignore)]`
//! on each field): the UI writes the file through `toml_edit`, and until a UI
//! save is shown to keep every fork key it does not get to edit them.

use serde::{Deserialize, Serialize};

use crate::sys::hotkey::Modifiers;

/// What happens to a display's windows while that display is disconnected.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy, Default)]
#[serde(rename_all = "snake_case")]
pub enum DisplacedWindows {
    /// They stay on their own desktops. Where every window and desktop was
    /// is recorded when the display leaves; the survivor's merged windows
    /// get a desktop made for them meanwhile; and when the display returns
    /// the scripting addition puts everything back where the record has it
    /// in one pass. Windows and desktops the user moved or made meanwhile
    /// stay as they were left, and so does a desktop they rearranged;
    /// `RestoreDepartureLayout` puts one back on demand. See
    /// `actor::reactor::display_record`.
    #[default]
    Spaces,
    /// They float on the surviving display, leaving its layout as it was. A
    /// layout that lost its screen does not get to reshape one that did not.
    Float,
    /// They are tiled into the surviving display's tree as one cluster.
    Tile,
}

/// Which macOS desktop `space create` and `space destroy` act on.
///
/// `CGSGetActiveSpace` answers with the desktop of whichever display owns the
/// menu bar, so a desktop shown on a display that holds no focus is invisible
/// to it. Switching the other display to an empty desktop takes no focus —
/// there is no window there to take it — and a destroy aimed at the empty
/// desktop in front of you then takes the one you were working in instead.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy, Default)]
#[serde(rename_all = "snake_case")]
pub enum SpaceCommandTarget {
    /// The desktop shown on the display under the pointer, falling back to the
    /// focused desktop when the pointer is not over a display rift manages.
    ///
    /// You reach a desktop on another display either by gesturing on that
    /// display or through a rift command that warps the pointer there, so the
    /// pointer is on the display you mean; and when you do mean the desktop
    /// holding the focused window, the pointer is almost always on that
    /// display too, because that is where you are working.
    #[default]
    Pointer,
    /// The focused desktop, whatever the pointer is over.
    Focus,
}

/// How rift changes the active macOS space.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy, Default)]
#[serde(rename_all = "snake_case")]
pub enum SpaceSwitchMethod {
    /// Use the scripting addition when it is loaded, and the gesture
    /// otherwise.
    ///
    /// The addition answers each switch with whether it issued it, and the
    /// gesture runs only on a refusal — the addition not loaded, or Dock not
    /// knowing the space — so the two never both act on one switch.
    Auto,
    /// Post a synthetic dock swipe at a velocity that makes the window server
    /// skip its slide. Needs no elevated privileges, and is the only option on
    /// a machine without the scripting addition. Because it drives the
    /// Dock's real swipe machinery, a single frame of movement is visible.
    #[default]
    Gesture,
    /// Ask the scripting addition to switch, which teleports with no
    /// animation at all. Requires the addition (and so the SIP configuration it
    /// needs); falls back to `Gesture` when it is not loaded.
    ScriptingAddition,
}

/// The timing of the animation that finishes a trackpad space switch.
///
/// After the fingers lift from a swipe between macOS spaces, Dock slides the
/// rest of the way with a velocity spring of its own. With this enabled, the
/// scripting addition replaces that spring with a fixed duration and a curve,
/// while Dock keeps tracking the fingers, rendering, and committing the switch.
/// It is applied at startup and on every config reload; `rift sa status` says
/// whether the addition found the routine in this Dock (`space switch step`).
///
/// ```toml
/// [settings.space_switch_animation]
/// enabled = true
/// duration_ms = 200
/// easing = "ease-out"        # or a cubic bezier: [0.25, 0.1, 0.25, 1.0]
/// ```
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone)]
#[serde(deny_unknown_fields)]
pub struct SpaceSwitchAnimationSettings {
    /// Replace Dock's spring with the duration and curve below. Needs the
    /// scripting addition.
    #[serde(default = "no")]
    pub enabled: bool,
    /// How long the slide takes once the fingers lift, whatever the distance
    /// left to cover.
    #[serde(default = "default_space_switch_duration_ms")]
    pub duration_ms: u64,
    /// The curve of that slide. See `Easing`.
    #[serde(default)]
    pub easing: Easing,
}

fn default_space_switch_duration_ms() -> u64 { 250 }

impl Default for SpaceSwitchAnimationSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            duration_ms: default_space_switch_duration_ms(),
            easing: Easing::default(),
        }
    }
}

/// A timing curve: one of the CSS names, or a cubic bezier given as its two
/// control points `[x1, y1, x2, y2]`, the way `cubic-bezier()` takes them.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy)]
#[serde(untagged)]
pub enum Easing {
    Named(EasingName),
    Bezier([f64; 4]),
}

impl Default for Easing {
    fn default() -> Self { Easing::Named(EasingName::default()) }
}

impl Easing {
    /// The control points, with the names resolved to their CSS definitions.
    pub fn bezier(self) -> [f64; 4] {
        match self {
            Easing::Bezier(points) => points,
            Easing::Named(name) => match name {
                EasingName::Linear => [0.0, 0.0, 1.0, 1.0],
                EasingName::Ease => [0.25, 0.1, 0.25, 1.0],
                EasingName::EaseIn => [0.42, 0.0, 1.0, 1.0],
                EasingName::EaseOut => [0.0, 0.0, 0.58, 1.0],
                EasingName::EaseInOut => [0.42, 0.0, 0.58, 1.0],
                EasingName::AppleDefault => [0.25, 0.1, 0.25, 1.0],
            },
        }
    }
}

/// The CSS timing-function names, plus Core Animation's default.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy, Default)]
#[serde(rename_all = "kebab-case")]
pub enum EasingName {
    Linear,
    Ease,
    EaseIn,
    #[default]
    EaseOut,
    EaseInOut,
    /// `kCAMediaTimingFunctionDefault`, the curve Core Animation uses when
    /// nothing else is asked for. The same points as `ease`, under the name
    /// people look for.
    AppleDefault,
}

/// What a modifier-held drag of a mouse button does.
///
/// Upstream's `[settings.drag_drop]` has a `MouseAction` of its own, with no
/// resize; this is the fork's `[settings.mouse]` vocabulary, which the merged
/// drag model maps onto (docs/upstream-sync-plan.md, decision 8).
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy, Default)]
#[serde(rename_all = "snake_case")]
pub enum MouseDragAction {
    /// Leave the button alone; the drag reaches the application as usual.
    #[default]
    None,
    /// Move the window under the cursor.
    Move,
    /// Resize the window under the cursor from its nearest corner.
    Resize,
}

/// Upstream's `[settings.drag_drop]` bindings travel the merged drag model in
/// this vocabulary too; they can only move.
impl From<super::MouseAction> for MouseDragAction {
    fn from(action: super::MouseAction) -> Self {
        match action {
            super::MouseAction::None => Self::None,
            super::MouseAction::Move => Self::Move,
        }
    }
}

/// A modifier-only spec, e.g. "Alt" or "Ctrl + Alt", held exactly.
///
/// Deserialized from a string rather than reusing `Modifiers` directly, whose
/// derived impl reads the raw bitfield integer. Unlike upstream's
/// `MouseModifier`, a combination is matched exactly, left and right sides
/// included (DR-15).
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub struct MouseDragModifier(pub Modifiers);

/// Written the way it is read — as the modifier's name — so a recorded
/// config (a trace header) deserializes again.
impl Serialize for MouseDragModifier {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where S: serde::Serializer {
        serializer.serialize_str(&self.0.to_string())
    }
}

impl<'de> Deserialize<'de> for MouseDragModifier {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where D: serde::Deserializer<'de> {
        let raw = String::deserialize(deserializer)?;
        crate::sys::hotkey::modifiers_from_str(&raw)
            .map(MouseDragModifier)
            .map_err(serde::de::Error::custom)
    }
}

/// yabai's `mouse_modifier` / `mouse_action1` / `mouse_action2`, which have no
/// equivalent in a stock rift: dragging a window there means grabbing its title
/// bar, and resizing means hitting its edge.
///
/// A modifier-drag resize works on a tiled window too: the pointer moves the
/// boundary it grabbed, which changes the split ratio rather than the frame.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub struct MouseSettings {
    /// Modifier that turns a drag into a move or resize. Omit to disable
    /// modifier-dragging entirely, which is the default.
    #[serde(default)]
    pub modifier: Option<MouseDragModifier>,
    /// What a modifier + left-button drag does.
    #[serde(default)]
    pub action1: MouseDragAction,
    /// What a modifier + right-button drag does.
    #[serde(default)]
    pub action2: MouseDragAction,
    /// Take over plain drags that grab a floating window by its top strip
    /// (title bar / tab bar): the app never sees the drag, rift moves the
    /// window. Stops apps that animate their own drags (Warp's tab bar)
    /// from fighting macOS over the display seam — the vibrating,
    /// snapping-back drag. Opt-in: it also swallows everything else a strip
    /// drag can mean (tearing a tab out into its own window, drag-to-tile,
    /// drag-to-menu-bar), which no heuristic can tell apart from a move.
    #[serde(default)]
    pub takeover_float_drags: bool,
    /// Resize a tiled window by dragging its edge, with no modifier held --
    /// the thing every other window manager does and a stock rift does not.
    /// The drag moves the boundary between two tiles, so both neighbours
    /// resize together; only interior boundaries are grabbed, leaving an
    /// app's own edge-resize on the outside of the layout alone.
    #[serde(default)]
    pub edge_resize: bool,
    /// How close to an edge the pointer has to be to grab it, in points.
    #[serde(default = "default_edge_grab_px")]
    pub edge_grab_px: f64,
}

fn default_edge_grab_px() -> f64 { 8.0 }

impl Default for MouseSettings {
    fn default() -> Self {
        Self {
            modifier: None,
            action1: MouseDragAction::default(),
            action2: MouseDragAction::default(),
            takeover_float_drags: false,
            edge_resize: false,
            edge_grab_px: default_edge_grab_px(),
        }
    }
}

impl MouseSettings {
    /// The action for a button, or `None` when modifier-dragging is off.
    pub fn action_for(&self, button: MouseDragButton) -> Option<(Modifiers, MouseDragAction)> {
        let modifier = self.modifier?.0;
        let action = match button {
            MouseDragButton::Left => self.action1,
            MouseDragButton::Right => self.action2,
        };
        (action != MouseDragAction::None).then_some((modifier, action))
    }
}

/// The button a `[settings.mouse]` action is bound to.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
pub enum MouseDragButton {
    Left,
    Right,
}

fn default_restore_max_age_secs() -> u64 { 120 }

fn default_autosave_secs() -> u64 { 60 }

/// Putting the layout back after rift restarts.
///
/// rift has always been able to save its layout and start from a saved one, but
/// only by hand: nothing wrote the file on the way out and nothing read it on
/// the way in. Under a float-by-default config that means re-tiling everything
/// after each restart.
///
/// Putting the *windows* back is deliberately not unconditional. Where each
/// window sat is only worth reasserting if rift is coming straight back up — a
/// crash respawn, a `brew services restart`, a dev rebuild. After a reboot or
/// an afternoon away the windows have moved on without it, and putting them
/// back would fight the user rather than help. `max_age_secs` is how long that
/// stays worth doing; `autosave_secs` keeps the file's timestamp tracking the
/// last moment rift was known to be alive, so the age measures downtime.
///
/// The desktops themselves have no such shelf life. Which layout a desktop is
/// in, and what workspaces it has, is a setting the user chose; it is as true
/// after a reboot as before one, so it is restored however old the snapshot is.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone)]
#[serde(deny_unknown_fields)]
pub struct LayoutRestoreSettings {
    /// Restore `~/.rift/layout.ron` at startup, if it is fresh enough. The
    /// `--restore` flag forces this on for one run regardless.
    #[serde(default = "no")]
    pub on_start: bool,
    /// How old the snapshot's *window positions* may be and still be put back,
    /// in seconds. Measured from when the file was last written. 0 puts back
    /// whatever is there. Past it the desktops still come back in the layouts
    /// they were in — that is a setting, not a snapshot of a moment — and only
    /// the windows are left where they now are.
    #[serde(default = "default_restore_max_age_secs")]
    pub max_age_secs: u64,
    /// Save the layout every this many seconds. 0 disables it, leaving only
    /// the save on shutdown — which a crash or a SIGKILL does not reach.
    #[serde(default = "default_autosave_secs")]
    pub autosave_secs: u64,
}

impl Default for LayoutRestoreSettings {
    fn default() -> Self {
        Self {
            on_start: false,
            max_age_secs: default_restore_max_age_secs(),
            autosave_secs: default_autosave_secs(),
        }
    }
}

/// The region shown while dragging a window, marking where it would land.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone)]
#[serde(deny_unknown_fields)]
pub struct DropOverlaySettings {
    #[serde(default = "no")]
    pub enabled: bool,
    /// Corner rounding, in points.
    #[serde(default = "default_drop_overlay_corner_radius")]
    pub corner_radius: f64,
    /// Use the clearer of the two Liquid Glass styles.
    #[serde(default = "no")]
    pub clear_style: bool,
    /// The colour washed over the region, as `[r, g, b, a]` in 0..1. The alpha
    /// is what reads as frost, since it is laid over the material rather than
    /// through it: lower it for a clearer pane, raise it for a firmer promise.
    /// Left out, it is the system blue at 0.28.
    #[serde(default)]
    pub tint: Option<[f64; 4]>,
    /// How far the region travels toward a new target each frame, 0..1.
    /// Higher is snappier; 1.0 removes the motion and snaps instead.
    #[serde(default = "default_drop_overlay_follow_rate")]
    pub follow_rate: f64,
}

fn default_drop_overlay_corner_radius() -> f64 { 10.0 }
fn default_drop_overlay_follow_rate() -> f64 { 0.35 }

impl Default for DropOverlaySettings {
    fn default() -> Self {
        Self {
            enabled: false,
            corner_radius: default_drop_overlay_corner_radius(),
            clear_style: false,
            tint: None,
            follow_rate: default_drop_overlay_follow_rate(),
        }
    }
}

/// The focus ring flashed over a window that the float toggle has just pulled
/// into the tiling tree, or pushed back out of it.
///
/// It exists for the case where the transition leaves no trace on screen: a
/// window whose own size already matched the frame the layout hands it does
/// not move, and one that lands in a stack covers its neighbours exactly.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone)]
#[serde(deny_unknown_fields)]
pub struct TileHaloSettings {
    #[serde(default = "no")]
    pub enabled: bool,
    /// Also flash, in `float_color` and drifting outward rather than springing
    /// in, when the toggle takes a window back out of the tree.
    #[serde(default = "yes")]
    pub on_float: bool,
    /// Also flash, as the toggle does, when a window opens straight into the
    /// tree: an app rule with `floating = false` tiling it on arrival, or
    /// tiling being the default. The window snaps into its slot on its own,
    /// and without the ring it reads as the app placing itself.
    #[serde(default = "yes")]
    pub on_open: bool,
    /// How far outside the frame the ring starts before it springs on, in
    /// points. 0 draws it in place and only fades it, which is also what
    /// macOS's Reduce Motion setting forces regardless of this value.
    #[serde(default = "default_tile_halo_grow")]
    pub grow: f64,
    /// Stroke width, in points.
    #[serde(default = "default_tile_halo_thickness")]
    pub thickness: f64,
    /// Corner rounding of the outermost ring, in points. Match it to the
    /// window corners of the macOS you are on; the inner rings derive theirs
    /// from this one so the curves stay concentric.
    #[serde(default = "default_tile_halo_corner_radius")]
    pub corner_radius: f64,
    /// The whole flash, in milliseconds. The last 40% of it is the fade.
    #[serde(default = "default_tile_halo_duration_ms")]
    pub duration_ms: f64,
    /// Colour of the ring when a window joins the tree, as `[r, g, b]` in
    /// 0..1. Left out, it takes the accent colour the user chose in System
    /// Settings, which is what makes it look like part of macOS.
    #[serde(default)]
    pub tile_color: Option<[f64; 3]>,
    /// Colour of the ring when a window leaves the tree. Left out, it is a
    /// neutral grey — macOS's register for "selected, but not the focus".
    #[serde(default)]
    pub float_color: Option<[f64; 3]>,
    /// Draw a fainter rim inside the ring for each window sharing the stack a
    /// window landed in, up to two. That landing is the one where nothing on
    /// screen moves at all, so the depth is the only thing distinguishing it
    /// from an ordinary tile.
    #[serde(default = "yes")]
    pub stack_depth: bool,
}

fn default_tile_halo_grow() -> f64 { 14.0 }
fn default_tile_halo_thickness() -> f64 { 3.5 }
fn default_tile_halo_corner_radius() -> f64 { 14.0 }
fn default_tile_halo_duration_ms() -> f64 { 420.0 }

impl Default for TileHaloSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            on_float: true,
            on_open: true,
            grow: default_tile_halo_grow(),
            thickness: default_tile_halo_thickness(),
            corner_radius: default_tile_halo_corner_radius(),
            duration_ms: default_tile_halo_duration_ms(),
            tile_color: None,
            float_color: None,
            stack_depth: true,
        }
    }
}

fn yes() -> bool { true }

fn no() -> bool { false }
