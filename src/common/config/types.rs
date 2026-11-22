use std::collections::BTreeMap;
use std::path::PathBuf;

use regex::RegexBuilder;
pub use rift_protocol::{AnimationEasing, ConfigCommand, LayoutMode, WorkspaceSelector};
use serde::{Deserialize, Serialize};
use serde_with::{DeserializeFromStr, SerializeDisplay};

use super::fork::*;
use super::{ConfigEnum, ConfigSchema};
use crate::actor::wm_controller::WmCommand;
use crate::common::collections::HashMap;
use crate::sys::hotkey::{Hotkey, HotkeySpec, Modifiers, modifiers_from_str};

pub const MAX_WORKSPACES: usize = 128;

// TODO: when to remove these?
pub(super) const DEPRECATED_MAP: &[(&str, &str)] = &[
    ("stack_windows", "toggle_stack"),
    ("unstack_windows", "toggle_stack"),
    ("toggle_tile_orientation", "toggle_orientation"),
];

pub fn data_dir() -> PathBuf { dirs::home_dir().unwrap().join(".rift") }
pub fn restore_file() -> PathBuf { data_dir().join("layout.ron") }
pub fn config_file() -> PathBuf {
    dirs::home_dir().unwrap().join(".config").join("rift").join("config.toml")
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, Eq, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceMode {
    /// Each macOS desktop has its own set of workspaces, numbered independently.
    ///
    /// The default in this fork, whose display record keeps a disconnected
    /// display's desktops and brings them back when it returns. Shared
    /// workspaces have no record of what a departing display took with it
    /// (docs/upstream-sync.md, "keep the fork's display restoration").
    #[default]
    PerDisplay,
    /// One set of workspaces across all displays. Each workspace belongs to one display at a time.
    Global,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct VirtualWorkspaceSettings {
    #[serde(default)]
    /// Each display has its own workspaces, numbered from 1. When off, workspaces are numbered
    /// across all displays, and each one stays on a single display.
    #[setting(
        label = "Displays have separate workspaces",
        aliases = "workspace mode global per display multiple monitors spaces",
        custom
    )]
    pub mode: WorkspaceMode,
    #[serde(default = "yes")]
    /// Organize windows into separate virtual workspaces.
    #[setting(ignore)]
    pub enabled: bool,
    #[serde(default = "default_workspace_count")]
    /// Number of virtual workspaces.
    #[setting(
        label = "Workspace count",
        custom,
        aliases = "workspace count number desktops spaces"
    )]
    pub default_workspace_count: usize,
    #[serde(default = "yes")]
    /// Automatically assign new windows to a workspace.
    // #[setting(
    //     label = "Auto-assign windows",
    //     aliases = "automatically assign apps workspaces"
    // )]
    #[setting(ignore)]
    pub auto_assign_windows: bool,
    #[serde(default = "yes")]
    /// Remember the focused window in each workspace.
    #[setting(label = "Preserve workspace focus", aliases = "remember active focus")]
    pub preserve_focus_per_workspace: bool,
    #[serde(default)]
    /// Return to the previous workspace when the active workspace is selected again.
    #[setting(
        label = "Switch back when selecting active workspace",
        aliases = "back and forth previous desktop"
    )]
    pub workspace_auto_back_and_forth: bool,
    #[serde(default, alias = "prevent_wrapping_around")]
    /// Stop workspace navigation at the first and last workspace.
    #[setting(label = "Prevent wrapping", aliases = "cycle last first workspace")]
    pub prevent_wrapping: bool,
    #[serde(default = "default_workspace_names")]
    /// Names assigned to virtual workspaces.
    #[setting(
        label = "Workspaces",
        custom,
        aliases = "names rename layout desktop space count number add remove"
    )]
    pub workspace_names: Vec<String>,
    #[serde(default)]
    /// Workspace used for new windows without another assignment.
    #[setting(label = "Default workspace", custom, aliases = "startup desktop space")]
    pub default_workspace: usize,
    #[serde(default)]
    /// Recheck workspace rules when a window title changes.
    #[setting(
        label = "Reapply rules when titles change",
        aliases = "application title updated match workspace"
    )]
    pub reapply_app_rules_on_title_change: bool,
    #[serde(default)]
    /// Assign matching applications and windows to workspaces.
    #[setting(label = "App rules", custom)]
    pub app_rules: Vec<AppWorkspaceRule>,
    #[serde(default)]
    /// Choose independent layouts and ordered display preferences for individual workspaces.
    #[setting(label = "Workspace rules", custom)]
    pub workspace_rules: Vec<WorkspaceLayoutRule>,
}

#[serde_with::serde_as]
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone)]
#[serde(deny_unknown_fields)]
pub struct WorkspaceLayoutRule {
    pub workspace: WorkspaceSelector,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub layout: Option<LayoutMode>,
    /// Ordered display UUIDs, names, or builtin/left/right/top/bottom selectors.
    /// The first eligible preference wins. Only applies when
    /// `mode = "global"`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[serde_as(as = "Option<serde_with::OneOrMany<_>>")]
    pub display: Option<Vec<String>>,
}

// Allow specifying a workspace by numeric index or by name in the config.
// This supports both `workspace = 2` and `workspace = "coding"` in app rules.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct AppWorkspaceRule {
    /// Application bundle identifier (e.g., "com.apple.Terminal")
    #[setting(custom)]
    pub app_id: Option<String>,
    /// Target workspace index (0 based) OR workspace name. If None, window goes to active workspace.
    #[setting(custom)]
    pub workspace: Option<WorkspaceSelector>,
    #[serde(default)]
    #[setting(custom)]
    pub floating: bool,
    /// Initial normalized position for a floating window. `(0, 0)` is the top-left
    /// and `(1, 1)` is the bottom-right of the available screen area.
    #[setting(custom)]
    pub position: Option<AppRulePosition>,
    /// Preferred window size in logical pixels.
    #[setting(custom)]
    pub size: Option<AppRuleSize>,
    /// Focus the window after applying this rule, switching virtual workspaces if needed.
    #[serde(default)]
    #[setting(custom)]
    pub focus: bool,
    /// An explicit management override. `false` makes the window invisible to Rift;
    /// `true` overrides normal manageability heuristics for a visible window. When
    /// omitted, the matching rule leaves Rift's normal manageability decision intact.
    #[serde(default)]
    #[setting(custom)]
    pub manage: Option<bool>,
    #[setting(custom)]
    pub app_name: Option<String>,
    /// Optional: Regular expression to match window title (applies to window.title)
    ///
    /// If present, this regex will be used when attempting to match a window by
    /// title.
    #[setting(custom)]
    pub title_regex: Option<String>,
    /// Optional: Substring to search for in window title (applies to window.title)
    ///
    /// If present, rift will internally treat this as a substring match and will
    /// construct a regex to match titles containing this substring. This allows
    /// people who don't want to write full regexes to match by a simple substring.
    #[setting(custom)]
    pub title_substring: Option<String>,

    /// Optional: Accessibility role to match (AXRole). If present, it must be a
    /// non-empty string and will be compared against the accessibility role
    /// reported by the AX APIs for a window (exact string match).
    #[setting(custom)]
    pub ax_role: Option<String>,

    /// Accessibility subrole must be non-empty and is compared against the subrole
    /// reported by the AX APIs for a window (exact string match).
    #[setting(custom)]
    pub ax_subrole: Option<String>,
    /// Required SLS window tags; all bits must be present.
    #[doc(hidden)]
    #[setting(ignore)]
    // Left out when unset, as TOML leaves it out, so a rule reads back the same
    // through `config set`'s JSON as through the file.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub window_tags: Option<u64>,
    /// Apply this rule only while the app has no tiled window anywhere.
    ///
    /// For an app whose extra windows are documents rather than places to
    /// work — a mail client's drafts and messages, a browser's Library and
    /// Page Info — the window worth tiling is the one it opens for itself and
    /// every later one is incidental. Those windows have nothing in common to
    /// match on: they report the same role and subrole as the main window, and
    /// their titles are whatever the user typed. Ordinality is the difference,
    /// so this matches on that instead of on another title pattern.
    ///
    /// The question asked is whether the app has a *tiled* window, not whether
    /// one has been seen before, which is what makes it survive the two cases
    /// that matter: closing every window and reopening tiles again, because
    /// nothing of the app's is tiled at that moment; and a splash screen
    /// cannot steal the slot, because rift never tiles one.
    ///
    /// Deliberately app-wide rather than per-desktop: a draft opened from a
    /// desktop the inbox is not on is still a draft. The cost is that the app
    /// cannot be auto-tiled on two desktops at once, which is the trade this
    /// key exists to make.
    #[serde(default)]
    #[setting(ignore)]
    pub only_first_window: bool,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub struct AppRulePosition {
    pub x: f64,
    pub y: f64,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy)]
#[serde(deny_unknown_fields)]
pub struct AppRuleSize {
    pub w: Option<f64>,
    pub h: Option<f64>,
}

impl Default for VirtualWorkspaceSettings {
    fn default() -> Self {
        Self {
            enabled: true,
            mode: WorkspaceMode::PerDisplay,
            default_workspace_count: default_workspace_count(),
            auto_assign_windows: true,
            preserve_focus_per_workspace: true,
            workspace_auto_back_and_forth: false,
            prevent_wrapping: false,
            workspace_names: default_workspace_names(),
            default_workspace: 0,
            reapply_app_rules_on_title_change: false,
            app_rules: Vec::new(),
            workspace_rules: Vec::new(),
        }
    }
}

impl VirtualWorkspaceSettings {
    pub fn workspace_name(&self, index: usize) -> String {
        self.workspace_names
            .get(index)
            .filter(|name| !name.is_empty())
            .cloned()
            .unwrap_or_else(|| format!("Workspace {}", index + 1))
    }

    pub fn resize(&mut self, count: usize) {
        self.default_workspace_count = count;
        // Invalid counts are left for the shared validator, without large allocations.
        if !(1..=MAX_WORKSPACES).contains(&count) {
            return;
        }
        let removed = self.workspace_names.iter().skip(count).cloned().collect::<Vec<_>>();
        self.workspace_names.truncate(count);
        self.default_workspace = self.default_workspace.min(count - 1);
        let removed_selector = |v: &WorkspaceSelector| match v {
            WorkspaceSelector::Index(i) => *i >= count,
            WorkspaceSelector::Name(n) => removed.contains(n),
        };
        self.workspace_rules.retain(|r| !removed_selector(&r.workspace));
        for r in &mut self.app_rules {
            if r.workspace.as_ref().is_some_and(removed_selector) {
                r.workspace = None;
            }
        }
    }

    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        if self.default_workspace_count == 0 {
            issues.push("default_workspace_count must be at least 1".to_string());
        }
        if self.default_workspace_count > MAX_WORKSPACES {
            issues.push(format!(
                "default_workspace_count should not exceed {} for performance reasons",
                MAX_WORKSPACES
            ));
        }

        if self.workspace_names.len() > self.default_workspace_count {
            issues.push("More workspace names provided than default_workspace_count".to_string());
        }

        if self.default_workspace >= self.default_workspace_count {
            issues.push(format!(
                "default_workspace ({}) must be less than default_workspace_count ({})",
                self.default_workspace, self.default_workspace_count
            ));
        }

        let mut names = crate::common::collections::HashMap::default();
        for index in 0..self.default_workspace_count.min(MAX_WORKSPACES) {
            let name = self.workspace_name(index);
            if let Some(first) = names.get(&name) {
                issues.push(format!(
                    "Duplicate workspace name {name:?} (workspaces {} and {}). Workspace names must be unique.",
                    first + 1, index + 1
                ));
            } else {
                names.insert(name, index);
            }
        }

        for (index, rule) in self.workspace_rules.iter().enumerate() {
            if rule.layout.is_none() && rule.display.is_none() {
                issues.push(format!("Workspace rule {index} has no layout or display"));
            }
            if let Some(preferences) = &rule.display
                && (preferences.is_empty()
                    || preferences.iter().any(|value| value.trim().is_empty()))
            {
                issues.push(format!("Workspace rule {index} display preferences must contain nonempty UUIDs, names, or keywords"));
            }
        }

        // Rules for different apps can share a title or AX role. A rule is only a duplicate
        // when it matches exactly the same windows as an earlier one, and since the earlier
        // rule wins a tie, the later one would never apply.
        let mut seen_matchers: crate::common::collections::HashMap<_, usize> = Default::default();

        for (index, rule) in self.app_rules.iter().enumerate() {
            fn field(value: &Option<String>) -> Option<&str> {
                value.as_deref().filter(|v| !v.is_empty())
            }
            let matcher = (
                field(&rule.app_id).map(str::to_ascii_lowercase),
                field(&rule.app_name).map(str::to_lowercase),
                field(&rule.title_regex).map(str::to_owned),
                field(&rule.title_substring).map(str::to_lowercase),
                field(&rule.ax_role).map(str::to_owned),
                field(&rule.ax_subrole).map(str::to_owned),
                rule.window_tags,
            );
            let first = *seen_matchers.entry(matcher).or_insert(index);
            if first != index {
                issues.push(format!(
                    "App rule {index} matches the same windows as rule {first}, so it never applies"
                ));
            }

            if rule.window_tags.is_some_and(|mask| mask == 0 || mask > i64::MAX as u64) {
                issues.push(format!(
                    "App rule {index} window_tags must be between 1 and 9223372036854775807"
                ));
            }

            let app_id_empty = rule.app_id.as_ref().map_or(true, |id| id.is_empty());
            if app_id_empty
                && rule.app_name.is_none()
                && rule.title_regex.is_none()
                && rule.title_substring.is_none()
                && rule.ax_role.is_none()
                && rule.ax_subrole.is_none()
                && rule.window_tags.is_none()
            {
                issues.push(format!(
                    "App rule {} needs at least one matching condition (application, title, Accessibility role, or raw window tags)",
                    index
                ));
            }

            if let Some(ref workspace) = rule.workspace {
                if let WorkspaceSelector::Index(idx) = workspace {
                    if *idx >= self.default_workspace_count {
                        issues.push(format!(
                            "App rule {} references workspace {} but only {} workspaces will be created",
                            index, idx, self.default_workspace_count
                        ));
                    }
                }
            }

            if let Some(position) = rule.position {
                if !position.x.is_finite()
                    || !position.y.is_finite()
                    || !(0.0..=1.0).contains(&position.x)
                    || !(0.0..=1.0).contains(&position.y)
                {
                    issues.push(format!(
                        "App rule {} position x and y must be finite values between 0 and 1",
                        index
                    ));
                }
                if !rule.floating {
                    issues.push(format!(
                        "App rule {} specifies position, but position only applies when floating = true",
                        index
                    ));
                }
            }

            if let Some(size) = rule.size {
                if size.w.is_none() && size.h.is_none() {
                    issues.push(format!(
                        "App rule {} size must specify at least one of w or h",
                        index
                    ));
                }
                if size.w.is_some_and(|value| !value.is_finite() || value <= 0.0)
                    || size.h.is_some_and(|value| !value.is_finite() || value <= 0.0)
                {
                    issues.push(format!(
                        "App rule {} size dimensions must be finite positive values",
                        index
                    ));
                }
            }

            if let Some(ref app_id) = rule.app_id {
                if !app_id.is_empty() && !app_id.contains('.') {
                    issues.push(format!(
                        "App rule {} has suspicious app_id '{}' (should be bundle identifier like 'com.example.app')",
                        index, app_id
                    ));
                }
            }

            if let Some(ref title_re) = rule.title_regex {
                if title_re.is_empty() {
                    issues.push(format!("App rule {} has empty title_regex", index));
                } else if let Err(error) =
                    RegexBuilder::new(title_re).case_insensitive(true).build()
                {
                    issues.push(format!(
                        "App rule {} has invalid title_regex '{}': {}",
                        index, title_re, error
                    ));
                }
            }

            if rule.manage == Some(false)
                && (rule.workspace.is_some()
                    || rule.floating
                    || rule.position.is_some()
                    || rule.size.is_some()
                    || rule.focus)
            {
                issues.push(format!(
                    "App rule {} sets manage = false, so its workspace, floating, position, size, and focus effects are ignored",
                    index
                ));
            }

            if rule.title_substring.as_deref() == Some("") {
                issues.push(format!("App rule {} has empty title_substring", index));
            }
            if rule.ax_role.as_deref() == Some("") {
                issues.push(format!("App rule {} has empty ax_role", index));
            }
            if rule.ax_subrole.as_deref() == Some("") {
                issues.push(format!("App rule {} has empty ax_subrole", index));
            }
        }

        issues
    }
}

#[derive(Serialize, Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct ConfigSource {
    pub settings: Settings,
    pub keys: std::collections::BTreeMap<String, WmCommand>,
    #[serde(default)]
    pub binding_modes:
        std::collections::BTreeMap<String, std::collections::BTreeMap<String, WmCommand>>,
    #[serde(default)]
    pub virtual_workspaces: VirtualWorkspaceSettings,
    /// Modifier combinations that can be reused in key bindings
    /// e.g., "comb1" = "Alt + Shift" allows using "comb1 + C" in keys
    #[serde(default)]
    pub modifier_combinations: std::collections::BTreeMap<String, String>,
}

#[derive(Serialize, Clone, Debug)]
pub struct Config {
    pub settings: Settings,
    pub keys: Vec<(Hotkey, WmCommand)>,
    #[serde(default)]
    pub binding_mode_specs: BindingModeSpecs,
    pub virtual_workspaces: VirtualWorkspaceSettings,
}

pub type BindingModeSpecs = Vec<(String, Vec<(String, WmCommand)>)>;

unsafe impl Send for Config {}
unsafe impl Sync for Config {}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
#[setting(group = "general")]
pub struct Settings {
    #[serde(default)]
    /// Animate windows when their layout changes.
    #[setting(
        label = "Animate window changes",
        group = "general",
        aliases = "animation transitions motion"
    )]
    pub animate: bool,
    #[serde(default = "default_animation_duration")]
    /// Duration of a window animation, in seconds.
    // #[setting(
    //     label = "Duration (seconds)",
    //     group = "general",
    //     enabled_by = "animate",
    //     aliases = "animation speed seconds"
    // )]
    #[setting(ignore)]
    pub animation_duration: f64,
    #[serde(default = "default_animation_fps")]
    /// Maximum number of frames per second during a window animation.
    // #[setting(
    //     label = "Frame rate",
    //     group = "general",
    //     enabled_by = "animate",
    //     aliases = "animation fps performance"
    // )]
    #[setting(ignore)]
    pub animation_fps: f64,
    #[serde(default)]
    /// The timing curve used for window animations.
    // #[setting(
    //     label = "Animation easing",
    //     group = "general",
    //     choices,
    //     enabled_by = "animate",
    //     aliases = "transition curve"
    // )]
    #[setting(ignore)]
    pub animation_easing: AnimationEasing,
    #[serde(default = "yes")]
    /// Start Rift with automatic tiling turned off.
    #[setting(
        label = "Start with tiling disabled",
        group = "general",
        aliases = "floating startup automatic tiling"
    )]
    pub default_disable: bool,
    #[serde(default = "yes")]
    /// Move the pointer into the window when focus changes.
    #[setting(
        label = "Move pointer to focused window",
        group = "pointer",
        aliases = "mouse follows focus cursor warp"
    )]
    pub mouse_follows_focus: bool,
    #[serde(default = "yes")]
    /// Hide the pointer after moving it into the focused window.
    #[setting(
        label = "Hide pointer after focusing",
        group = "pointer",
        enabled_by = "mouse_follows_focus",
        aliases = "hide mouse cursor"
    )]
    pub mouse_hides_on_focus: bool,
    #[serde(default = "yes")]
    /// Focus a window when the pointer moves over it.
    #[setting(
        label = "Focus follows pointer",
        group = "pointer",
        order = 0,
        aliases = "ffm focus follows mouse hover autofocus"
    )]
    pub focus_follows_mouse: bool,
    /// Treat vertically stacked displays as a horizontal pointer chain.
    /// `top-to-bottom` maps higher displays to the left; `bottom-to-top` reverses it.
    #[serde(default)]
    #[setting(ignore)]
    pub horizontal_mouse_warp: Option<HorizontalMouseWarp>,
    /// Hotkey that disables focus-follows-mouse while held.
    /// Accepts either a full hotkey (e.g. "Ctrl + A") or a modifier-only spec (e.g. "Ctrl")
    #[serde(default)]
    #[setting(ignore)]
    pub focus_follows_mouse_disable_hotkey: Option<HotkeySpec>,
    /// Apps that should not trigger automatic workspace switching when activated.
    /// List of bundle identifiers (e.g., "com.apple.Spotlight") that often
    /// inappropriately steal focus and shouldn't cause workspace switches.
    #[serde(default)]
    #[setting(
        label = "Autofocus blacklist",
        group = "advanced",
        custom,
        aliases = "focus exclude ignore app"
    )]
    pub auto_focus_blacklist: Vec<String>,
    /// Apps the mouse should never be warped onto when `mouse_follows_focus` is
    /// on. List of bundle identifiers. Screenshot and overlay tools are the
    /// usual case: they take focus for a transient, often invisible window, and
    /// dragging the cursor onto it interrupts whatever the user was pointing at.
    /// Focus itself is unaffected — only the warp is suppressed.
    #[serde(default)]
    #[setting(ignore)]
    pub mouse_follows_focus_blacklist: Vec<String>,
    /// How to change the active macOS space. See `SpaceSwitchMethod`.
    #[serde(default)]
    #[setting(ignore)]
    pub space_switch_method: SpaceSwitchMethod,
    /// Which desktop `space create` and `space destroy` act on. See
    /// `SpaceCommandTarget`.
    #[serde(default)]
    #[setting(ignore)]
    pub space_target: SpaceCommandTarget,
    /// The timing of the trackpad space switch. See
    /// `SpaceSwitchAnimationSettings`.
    #[serde(default)]
    #[setting(ignore)]
    pub space_switch_animation: SpaceSwitchAnimationSettings,
    /// Remember a display's layout when it disconnects (unplug, sleep, lid
    /// close) and put it back when the same display returns, moving its
    /// windows home through the scripting addition. macOS hands a returning
    /// display a brand-new space, so without this the old layout is orphaned
    /// and every window is left piled on whichever display survived.
    #[serde(default = "yes")]
    #[setting(ignore)]
    pub restore_display_layouts: bool,
    /// Where a disconnected display's windows go in the meantime. See
    /// `DisplacedWindows`.
    #[serde(default)]
    #[setting(ignore)]
    pub displaced_windows: DisplacedWindows,
    /// Modifier-drag: hold a modifier and drag anywhere in a window to move or
    /// resize it, instead of aiming for its title bar or edges.
    #[serde(default)]
    #[setting(ignore)]
    pub mouse: MouseSettings,
    #[serde(default)]
    #[setting(ignore)]
    pub layout: LayoutSettings,
    #[serde(default)]
    #[setting(ignore)]
    pub ui: UiSettings,
    /// Trackpad gesture settings
    #[serde(default)]
    #[setting(ignore)]
    pub gestures: GestureSettings,
    /// Modifier-assisted dragging and tiled-window drop settings.
    #[serde(default)]
    #[setting(ignore)]
    pub drag_drop: DragDropSettings,

    /// Commands to run on startup (e.g., for subscribing to events)
    #[serde(default)]
    #[setting(
        label = "Startup commands",
        group = "advanced",
        custom,
        aliases = "launch run shell exec"
    )]
    pub run_on_start: Vec<String>,

    /// Enable hot-reloading of the config file when it changes
    #[serde(default = "yes")]
    /// Reload the configuration automatically when the file changes.
    #[setting(
        label = "Reload config when edited externally",
        group = "advanced",
        aliases = "configuration file automatic reload toml"
    )]
    pub hot_reload: bool,

    /// Carrying the layout across a restart. See `LayoutRestoreSettings`.
    #[serde(default)]
    #[setting(ignore)]
    pub layout_restore: LayoutRestoreSettings,
}

#[derive(Serialize, Deserialize, Debug, Copy, Clone, Eq, PartialEq)]
#[serde(rename_all = "kebab-case")]
pub enum HorizontalMouseWarp {
    TopToBottom,
    BottomToTop,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default)]
#[serde(deny_unknown_fields)]
pub struct UiSettings {
    #[serde(default)]
    pub menu_bar: MenuBarSettings,
    #[serde(default)]
    pub stack_line: StackLineSettings,
    #[serde(default)]
    pub mission_control: MissionControlSettings,
    #[serde(default)]
    pub drop_overlay: DropOverlaySettings,
    #[serde(default)]
    pub tile_halo: TileHaloSettings,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
#[setting(group = "main")]
pub struct GestureSettings {
    /// Enable horizontal swipes to switch virtual workspaces
    #[serde(default)]
    #[setting(label = "Enabled", group = "main")]
    pub enabled: bool,
    /// If true, consume horizontal swipe events owned by Rift so macOS and the
    /// foreground app do not also handle them.
    #[serde(default = "yes")]
    #[setting(label = "Consume macOS workspace swipe", group = "main")]
    pub consume_dock_swipe: bool,
    /// Invert horizontal direction (swap next/prev)
    #[serde(default)]
    #[setting(label = "Invert direction", group = "main")]
    pub invert_horizontal_swipe: bool,
    /// Maximum absolute Y delta allowed for the gesture to count as horizontal
    #[serde(default = "default_swipe_vertical_tolerance")]
    #[setting(label = "Vertical tolerance", group = "advanced")]
    pub swipe_vertical_tolerance: f64,
    /// If true, attempt to skip empty workspaces on swipe (if supported)
    #[serde(default)]
    #[setting(label = "Skip empty workspaces", group = "main")]
    pub skip_empty: bool,
    /// Number of fingers required for swipe (default = 3)
    #[serde(default = "default_swipe_fingers")]
    #[setting(label = "Fingers", group = "main")]
    pub fingers: usize,
    /// Normalized horizontal distance (0..1) required to fire a swipe
    #[serde(default = "default_distance_pct")]
    #[setting(label = "Distance (%)", group = "advanced", scale = 100.0)]
    pub distance_pct: f64,
    /// Enable haptic feedback when a swipe commits
    #[serde(default = "yes")]
    #[setting(label = "Haptic feedback", group = "main")]
    pub haptics_enabled: bool,
    /// Haptic feedback pattern (generic | alignment | level_change)
    #[serde(default)]
    #[setting(label = "Haptic pattern", group = "advanced", choices)]
    pub haptic_pattern: HapticPattern,
}

impl Default for GestureSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            consume_dock_swipe: true,
            invert_horizontal_swipe: false,
            swipe_vertical_tolerance: default_swipe_vertical_tolerance(),
            skip_empty: true,
            fingers: default_swipe_fingers(),
            distance_pct: default_distance_pct(),
            haptics_enabled: true,
            haptic_pattern: HapticPattern::LevelChange,
        }
    }
}

///
/// Serialized values are `cmd`, `alt`, `shift`, `ctrl`, `fn`, or a combination in
/// key-binding syntax such as `Ctrl + Alt + Shift + Meta`.
#[derive(Debug, PartialEq, Clone, Copy, Default, Eq, SerializeDisplay, DeserializeFromStr)]
pub enum MouseModifier {
    /// Globe/Fn. This is the default because it rarely conflicts with apps.
    #[default]
    Fn,
    /// One or more modifier families. One family matches while held, two or more match exactly.
    Keys(Modifiers),
}

impl std::str::FromStr for MouseModifier {
    type Err = anyhow::Error;

    /// Parses a key binding's modifiers, such as `command` or `Ctrl + Alt`. Left/right
    /// spellings stand for either side.
    fn from_str(spec: &str) -> Result<Self, Self::Err> {
        if spec.trim().eq_ignore_ascii_case("fn") {
            return Ok(Self::Fn);
        }

        Ok(Self::Keys(modifiers_from_str(spec)?.families()))
    }
}

impl std::fmt::Display for MouseModifier {
    /// Use the legacy canonical names when serializing single modifiers.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Fn => f.write_str("fn"),
            Self::Keys(Modifiers::META) => f.write_str("cmd"),
            Self::Keys(Modifiers::ALT) => f.write_str("alt"),
            Self::Keys(Modifiers::SHIFT) => f.write_str("shift"),
            Self::Keys(Modifiers::CONTROL) => f.write_str("ctrl"),
            Self::Keys(modifiers) => write!(f, "{modifiers}"),
        }
    }
}

/// Operation reserved for a modifier-plus-mouse-button gesture.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, Eq, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum MouseAction {
    /// Do not capture this button; the click is delivered normally.
    #[setting(label = "Pass through")]
    None,
    /// Move a window from anywhere inside it.
    #[default]
    #[setting(label = "Move window")]
    Move,
}

/// Action used when a tiled window is released in another tile's center zone.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, Eq, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum MouseDropAction {
    /// Exchange the source and target's logical layout positions.
    #[default]
    Swap,
    /// Move the source into the target's stack/group and select the source.
    Stack,
}

/// Modifier mouse actions and native tiled-window drop settings.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct DragDropSettings {
    /// Enable trackpad feedback after a successful window drop.
    #[serde(default = "yes")]
    #[setting(label = "Haptic feedback", order = 7)]
    pub haptics_enabled: bool,
    /// Enables native drag targeting and modifier mouse actions.
    #[serde(default = "yes")]
    #[setting(order = 0)]
    pub enabled: bool,
    /// Modifier held with `action1` or `action2`: `cmd`, `alt`, `shift`, `ctrl`, `fn`,
    /// or a combination such as `Ctrl + Alt + Shift + Meta` (`fn` can't be combined).
    /// Left/right spellings such as `AltRight` match either side. A single modifier works
    /// while held; a combination must be held exactly.
    #[serde(default)]
    #[setting(custom, order = 1)]
    pub modifier: MouseModifier,
    /// Left-button action while the configured modifier is held. Off by
    /// default in this fork, whose modifier drags are `[settings.mouse]`.
    #[serde(default = "default_mouse_action_none")]
    #[setting(label = "Primary button", choices, order = 2)]
    pub action1: MouseAction,
    /// Right-button action while the configured modifier is held.
    #[serde(default = "default_mouse_action_none")]
    #[setting(label = "Secondary button", choices, order = 3)]
    pub action2: MouseAction,
    /// Center-zone action for tiled move drops.
    #[serde(default)]
    #[setting(label = "Drop in center", choices, order = 4)]
    pub drop_action: MouseDropAction,
    /// Depth of each edge zone as a fraction of the destination window's size.
    /// Valid values are `0.10..=0.45`; the default is `0.25`.
    #[serde(default = "default_drop_zone_fraction")]
    #[setting(label = "Center drop zone (%)", scale = 100.0, order = 5)]
    pub drop_zone_fraction: f64,
    /// Shows a translucent, rounded WindowServer overlay for the pending drop.
    /// The overlay is updated only when the target tile or drop zone changes.
    #[serde(default = "yes")]
    #[setting(label = "Show drop preview", order = 6)]
    pub preview: bool,
}

impl Default for DragDropSettings {
    fn default() -> Self {
        Self {
            enabled: true,
            haptics_enabled: true,
            modifier: MouseModifier::Fn,
            action1: MouseAction::None,
            action2: MouseAction::None,
            drop_action: MouseDropAction::Swap,
            drop_zone_fraction: default_drop_zone_fraction(),
            preview: true,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum MenuBarDisplayMode {
    #[default]
    All,
    Active,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum ActiveWorkspaceLabel {
    #[default]
    Index,
    Name,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum WorkspaceDisplayStyle {
    #[default]
    Layout,
    Label,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct MenuBarSettings {
    #[serde(default = "yes")]
    /// Show Rift and workspace information in the menu bar.
    #[setting(label = "Show menu bar indicator")]
    pub enabled: bool,
    #[serde(default)]
    /// Include workspaces without windows in the menu bar.
    #[setting(label = "Show empty workspaces")]
    pub show_empty: bool,
    #[serde(default = "yes")]
    /// Show the active binding mode beside workspaces, except in default mode.
    #[setting(label = "Show binding mode", enabled_by = "enabled")]
    pub show_binding_mode: bool,
    #[serde(default)]
    /// Only show workspaces from the display currently hosting the active menu bar.
    #[setting(label = "Only show current display", enabled_by = "enabled")]
    pub current_display_only: bool,
    #[serde(default)]
    /// Choose whether to show all workspaces or only the active one.
    #[setting(label = "Workspaces to show", choices, enabled_by = "enabled")]
    pub mode: MenuBarDisplayMode,
    #[serde(default)]
    /// Choose workspace numbers or names when using the label display style.
    #[setting(label = "Workspace labels", choices, enabled_by = "enabled")]
    pub active_label: ActiveWorkspaceLabel,
    #[serde(default)]
    /// Show workspace labels or layout indicators.
    #[setting(label = "Display style", choices, enabled_by = "enabled")]
    pub display_style: WorkspaceDisplayStyle,
    #[serde(default)]
    /// Wrap workspace labels or layout indicators in brackets when a window is fullscreen.
    #[setting(label = "Show fullscreen indicator", enabled_by = "enabled")]
    pub show_fullscreen_indicator: bool,
    #[serde(default = "default_layout_folder")]
    /// Folder containing custom layout indicator images.
    #[setting(label = "Layout folder", custom, enabled_by = "enabled")]
    pub layout_folder: PathBuf,
}

impl MenuBarSettings {
    pub fn resolved_layout_folder(&self) -> PathBuf {
        let Ok(relative) = self.layout_folder.strip_prefix("~") else {
            return self.layout_folder.clone();
        };
        dirs::home_dir()
            .map(|home| home.join(relative))
            .unwrap_or_else(|| self.layout_folder.clone())
    }
}

impl Default for MenuBarSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            show_empty: false,
            show_binding_mode: true,
            current_display_only: false,
            mode: MenuBarDisplayMode::default(),
            active_label: ActiveWorkspaceLabel::default(),
            display_style: WorkspaceDisplayStyle::default(),
            show_fullscreen_indicator: false,
            layout_folder: default_layout_folder(),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct StackLineSettings {
    /// Show native Liquid Glass tabs beside stacked windows.
    #[serde(default = "yes")]
    #[setting(label = "Enabled")]
    pub enabled: bool,
    #[serde(default)]
    /// What hovering a tab does: just highlight it, or select it as a click would.
    #[setting(label = "Interaction", choices, enabled_by = "enabled")]
    pub hover: StackLineHoverMode,
    #[serde(default)]
    /// Where the tabs sit for a horizontal stack.
    #[setting(label = "Horizontal placement", choices, enabled_by = "enabled")]
    pub horiz_placement: HorizontalPlacement,
    #[serde(default)]
    /// Where the tabs sit for a vertical stack; their titles run along the bar.
    #[setting(label = "Vertical placement", choices, enabled_by = "enabled")]
    pub vert_placement: VerticalPlacement,
    #[serde(default = "default_stack_line_thickness")]
    /// Thickness of the tab bar, in points (at least 20).
    #[setting(label = "Thickness (points)", enabled_by = "enabled")]
    pub thickness: f64,
    #[serde(default)]
    /// Space between the tab bar and its windows, in points.
    #[setting(label = "Spacing (points)", enabled_by = "enabled")]
    pub spacing: f64,
}

impl Default for StackLineSettings {
    fn default() -> Self {
        Self {
            enabled: true,
            hover: StackLineHoverMode::default(),
            horiz_placement: HorizontalPlacement::default(),
            vert_placement: VerticalPlacement::default(),
            thickness: default_stack_line_thickness(),
            spacing: 0.0,
        }
    }
}

fn default_stack_line_thickness() -> f64 { cgs::tabs::TabBar::HEIGHT }

impl StackLineSettings {
    /// The native tab bar is unusable below this thickness.
    pub const MIN_THICKNESS: f64 = 20.0;

    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();
        if !self.thickness.is_finite() || self.thickness < Self::MIN_THICKNESS {
            issues.push(format!(
                "ui.stack_line.thickness must be at least {}, got {}",
                Self::MIN_THICKNESS,
                self.thickness
            ));
        }
        if !self.spacing.is_finite() || self.spacing < 0.0 {
            issues.push(format!(
                "ui.stack_line.spacing must be non-negative, got {}",
                self.spacing
            ));
        }
        issues
    }
}

/// Values keep their pre-native meanings so existing configs behave as before.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum StackLineHoverMode {
    /// Hovering a tab selects it, as a click would.
    #[setting(label = "Select on hover")]
    Click,
    /// Hovering only highlights a tab; click to select it.
    #[default]
    #[setting(label = "Click to select")]
    Hover,
}

impl StackLineHoverMode {
    pub fn selects_on_hover(self) -> bool { self == Self::Click }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum HorizontalPlacement {
    #[default]
    Top,
    Bottom,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum VerticalPlacement {
    #[default]
    Left,
    Right,
}

/// Space a stack gives up to its tab bar, and on which edge.
#[derive(Debug, PartialEq, Clone, Copy, Default)]
pub struct StackLineReserve {
    pub thickness: f64,
    pub spacing: f64,
    pub horiz: HorizontalPlacement,
    pub vert: VerticalPlacement,
}

impl StackLineReserve {
    /// Thickness plus spacing; nothing when the bar is absent.
    pub fn total(&self) -> f64 {
        if self.thickness > 0.0 {
            self.thickness + self.spacing
        } else {
            0.0
        }
    }

    /// The reservation along one axis of a node of `kind`. Horizontal stacks give up
    /// height for a bar above or below; vertical stacks give up width for one beside.
    pub fn on_axis(&self, kind: crate::layout_engine::LayoutKind, horizontal: bool) -> f64 {
        use crate::layout_engine::LayoutKind::*;
        match (kind, horizontal) {
            (HorizontalStack, false) | (VerticalStack, true) => self.total(),
            _ => 0.0,
        }
    }

    /// Shrinks a stack's frame to leave room for its bar.
    pub fn inset(
        &self,
        mut rect: objc2_core_foundation::CGRect,
        horizontal_stack: bool,
    ) -> objc2_core_foundation::CGRect {
        let reserve = self.total();
        if horizontal_stack {
            let reserve = reserve.min(rect.size.height);
            if self.horiz == HorizontalPlacement::Top {
                rect.origin.y += reserve;
            }
            rect.size.height -= reserve;
        } else {
            let reserve = reserve.min(rect.size.width);
            if self.vert == VerticalPlacement::Left {
                rect.origin.x += reserve;
            }
            rect.size.width -= reserve;
        }
        rect
    }

    /// The bar's own frame along the reserved edge of a stack's frame, never beyond it.
    pub fn bar(
        &self,
        rect: objc2_core_foundation::CGRect,
        horizontal_stack: bool,
    ) -> objc2_core_foundation::CGRect {
        use objc2_core_foundation::{CGPoint, CGRect, CGSize};
        let (o, s) = (rect.origin, rect.size);
        let t = self.thickness.min(if horizontal_stack { s.height } else { s.width }).max(0.0);
        match (horizontal_stack, self.horiz, self.vert) {
            (true, HorizontalPlacement::Top, _) => CGRect::new(o, CGSize::new(s.width, t)),
            (true, HorizontalPlacement::Bottom, _) => {
                CGRect::new(CGPoint::new(o.x, o.y + s.height - t), CGSize::new(s.width, t))
            }
            (false, _, VerticalPlacement::Left) => CGRect::new(o, CGSize::new(t, s.height)),
            (false, _, VerticalPlacement::Right) => {
                CGRect::new(CGPoint::new(o.x + s.width - t, o.y), CGSize::new(t, s.height))
            }
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct MissionControlSettings {
    /// Overview-only shortcuts. An omitted map uses the built-in bindings.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    #[setting(ignore)]
    pub keys: Option<BTreeMap<String, OverviewCommand>>,
    #[serde(default)]
    /// Release the shortcut key and all modifier keys to switch to the selected window or workspace.
    /// When turned off, press Return or click to switch.
    #[setting(
        label = "Switch windows when shortcut keys are released",
        enabled_by = "enabled"
    )]
    pub activate_on_hotkey_release: bool,
    /// Include workspaces without windows in Overview.
    #[serde(default = "yes")]
    #[setting(label = "Show empty workspaces", enabled_by = "enabled")]
    pub show_empty_workspaces: bool,
    #[serde(default = "yes")]
    /// Show a preview of each window in Overview. Requires Screen Recording permission.
    #[setting(label = "Window previews", enabled_by = "enabled")]
    pub window_previews: bool,
    /// Hide the camera and navigation controls in the corner of Overview.
    #[serde(default)]
    #[setting(label = "Hide toolbar", enabled_by = "enabled")]
    pub hide_toolbar: bool,
    #[serde(default)]
    /// Enable the workspace Overview. Requires restarting Rift.
    #[setting(label = "Enabled", order = 0)]
    pub enabled: bool,
    #[serde(default)]
    /// Fade Overview labels and decorations in and out.
    #[setting(label = "Fade transitions", enabled_by = "enabled")]
    pub fade_enabled: bool,
    #[serde(default = "default_mission_control_fade_duration_ms")]
    /// Duration of Overview entry and camera navigation, in milliseconds.
    #[setting(label = "Animation duration", unit = "ms", enabled_by = "enabled")]
    pub fade_duration_ms: f64,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum OverviewCommand {
    ZoomIn,
    ZoomOut,
    ActualSize,
    FitWorkspace,
    FitAllWorkspaces,
}

impl MissionControlSettings {
    pub fn keymap(&self) -> &BTreeMap<String, OverviewCommand> {
        use OverviewCommand::*;
        static DEFAULTS: std::sync::LazyLock<BTreeMap<String, OverviewCommand>> =
            std::sync::LazyLock::new(|| {
                let mut keys = BTreeMap::from([
                    ("F".into(), FitWorkspace),
                    ("Shift + F".into(), FitAllWorkspaces),
                ]);
                for (key, command) in [("Equal", ZoomIn), ("Minus", ZoomOut), ("0", ActualSize)] {
                    // Preserve the original zoom keys, which accepted Meta and Shift independently.
                    for prefix in ["", "Meta + ", "Shift + ", "Meta + Shift + "] {
                        keys.insert(format!("{prefix}{key}"), command);
                    }
                }
                keys
            });
        self.keys.as_ref().unwrap_or(&DEFAULTS)
    }
}

fn default_mission_control_fade_duration_ms() -> f64 { 180.0 }

fn default_drop_zone_fraction() -> f64 { 0.25 }

fn default_mouse_action_none() -> MouseAction { MouseAction::None }

fn default_master_stack_ratio() -> f64 { 0.6 }

fn default_master_stack_count() -> usize { 1 }

fn default_scrolling_column_width_ratio() -> f64 { 0.7 }
fn default_scrolling_preset_column_widths() -> Vec<f64> { vec![1.0 / 3.0, 0.5, 2.0 / 3.0] }

fn default_scrolling_min_column_width_ratio() -> f64 { 0.3 }

fn default_scrolling_max_column_width_ratio() -> f64 { 0.9 }

impl StackLineSettings {
    pub fn reserve(&self) -> StackLineReserve {
        StackLineReserve {
            thickness: if self.enabled {
                self.thickness.max(0.0)
            } else {
                0.0
            },
            spacing: self.spacing,
            horiz: self.horiz_placement,
            vert: self.vert_placement,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default)]
#[serde(rename_all = "snake_case")]
pub enum WindowInsertionPoint {
    /// Insert a new window immediately after the current selection.
    #[default]
    NextToSelection,
    /// Append a new window at the end of the layout tree.
    EndOfTree,
}

/// Options understood by every layout system.
///
/// These fields are flattened into both `[settings.layout]` and every
/// per-layout table. A per-layout value overrides the layout-wide value.
#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct BaseLayoutSettings {
    /// Where newly managed windows are inserted.
    #[serde(default)]
    #[setting(label = "New window position", custom)]
    pub window_insertion_point: Option<WindowInsertionPoint>,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct TraditionalLayoutSettings {
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Use Sway-style sibling normalization when inserting nodes. New nodes receive the
    /// average sibling weight instead of splitting the selected node's share.
    #[serde(default = "yes")]
    #[setting(label = "Keep windows equally sized")]
    pub equalize_nodes: bool,
}

impl Default for TraditionalLayoutSettings {
    fn default() -> Self {
        Self {
            base: BaseLayoutSettings::default(),
            equalize_nodes: true,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct BspLayoutSettings {
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Center a lone window at this width-to-height ratio.
    #[setting(label = "Single window aspect ratio", custom)]
    pub single_window_aspect_ratio: Option<f64>,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct LayoutSettings {
    /// Settings inherited by every layout type unless overridden by its table.
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Layout used by workspaces without their own layout override.
    #[serde(default)]
    #[setting(label = "Default layout", choices)]
    pub mode: LayoutMode,
    /// Whether directional focus may land on a floating window.
    ///
    /// Off by default, matching upstream: when the focused window floats,
    /// left/right/up/down move between floating windows. Set true for yabai's
    /// behaviour, where directional focus only ever walks the tiling tree and
    /// floating windows are reached another way.
    #[serde(default = "no")]
    #[setting(ignore)]
    pub directional_focus_skips_floating: bool,
    /// Whether directional focus and movement continue onto the neighbouring
    /// display when they reach the edge of the tree.
    ///
    /// On by default, matching upstream. yabai resolved a direction inside a
    /// single view, so focusing or swapping simply stopped at the edge and a
    /// window changed display only when told to; set false for that.
    #[serde(default = "yes")]
    #[setting(ignore)]
    pub move_across_displays: bool,
    /// Traditional layout configuration
    #[serde(default)]
    #[setting(ignore)]
    pub traditional: TraditionalLayoutSettings,
    /// BSP layout configuration
    #[serde(default)]
    #[setting(ignore)]
    pub bsp: BspLayoutSettings,
    /// Stack system configuration
    #[serde(default)]
    #[setting(ignore)]
    pub stack: StackSettings,
    /// Master/stack layout configuration
    #[serde(default)]
    #[setting(ignore)]
    pub master_stack: MasterStackSettings,
    #[serde(default)]
    #[setting(ignore)]
    pub gaps: GapSettings,
    /// Bundle ids of apps that draw their own dock, whose space rift keeps
    /// clear the way it does for Apple's Dock.
    ///
    /// macOS lets no app reserve screen space, so tiles otherwise run
    /// underneath a third-party dock. rift finds the dock's window against a
    /// screen edge and measures the bar inside it through Accessibility, and
    /// gives the space back while the dock is hidden. Empty to turn it off.
    #[serde(default = "default_external_docks")]
    #[setting(ignore)]
    pub external_docks: Vec<String>,
    /// Scrolling layout configuration (niri-style columns)
    #[serde(default)]
    #[setting(ignore)]
    pub scrolling: ScrollingLayoutSettings,
}

/// Written out rather than derived: a derived `Default` turned
/// `move_across_displays` off, where the config's own default turns it on, so
/// everything that starts from `LayoutSettings::default()` -- the unit tests'
/// engines and reactors among them -- stopped every move at the display edge
/// (FO-17). The rest is what the derive gave.
impl Default for LayoutSettings {
    fn default() -> Self {
        Self {
            base: BaseLayoutSettings::default(),
            mode: LayoutMode::default(),
            directional_focus_skips_floating: false,
            move_across_displays: true,
            traditional: TraditionalLayoutSettings::default(),
            bsp: BspLayoutSettings::default(),
            stack: StackSettings::default(),
            master_stack: MasterStackSettings::default(),
            gaps: GapSettings::default(),
            external_docks: Vec::new(),
            scrolling: ScrollingLayoutSettings::default(),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct ScrollingLayoutSettings {
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Whether to animate windows moving in the scrolling layout
    /// HIGHLY RECOMMENDED to leave this enabled.
    #[serde(default = "default_scrolling_animate")]
    #[setting(
        label = "Animate navigation",
        custom,
        aliases = "animation transitions motion"
    )]
    pub animate: Option<bool>,
    /// Default width of the active column, as a fraction of the screen width.
    #[serde(default = "default_scrolling_column_width_ratio")]
    #[setting(
        label = "Default column width",
        custom,
        aliases = "column width sizing percentages tiling"
    )]
    pub column_width_ratio: f64,
    /// Proportional column widths cycled in configured order.
    #[serde(default = "default_scrolling_preset_column_widths")]
    #[setting(
        label = "Width presets",
        custom,
        aliases = "column width presets cycle sizes"
    )]
    pub preset_column_widths: Vec<f64>,
    /// Keep a window's existing column width when it enters scrolling layout.
    #[serde(default = "yes")]
    #[setting(label = "Preserve window sizes")]
    pub preserve_window_sizes: bool,
    /// Fill the usable width when a workspace has only one scrolling column.
    /// The column's stored width is restored when another column is added.
    #[serde(default)]
    #[setting(label = "Expand single column", custom)]
    pub expand_single_column: bool,
    /// Minimum column width ratio allowed by resize commands.
    #[serde(default = "default_scrolling_min_column_width_ratio")]
    #[setting(
        label = "Minimum width",
        scale = 100.0,
        unit = "%",
        aliases = "minimum column width sizing percentages tiling"
    )]
    pub min_column_width_ratio: f64,
    /// Maximum column width ratio allowed by resize commands.
    #[serde(default = "default_scrolling_max_column_width_ratio")]
    #[setting(
        label = "Maximum width",
        scale = 100.0,
        unit = "%",
        aliases = "maximum column width sizing percentages tiling"
    )]
    pub max_column_width_ratio: f64,
    /// Sparse width overrides keyed by display UUID.
    #[serde(default)]
    #[setting(label = "Display settings", custom)]
    pub per_display: HashMap<String, ScrollingWidthOverride>,
    /// Alignment for the focused column (left, center, right).
    #[serde(default)]
    #[setting(label = "Alignment", choices)]
    pub alignment: ScrollingAlignment,
    /// Horizontal focus navigation behavior:
    /// - niri: reveal only as needed based on navigation direction.
    /// - anchored: always align focused column to `alignment`.
    /// Gesture release pans freely in niri mode and snaps to alignment in anchored mode.
    #[serde(default)]
    #[setting(label = "Focus navigation", choices)]
    pub focus_navigation_style: ScrollingFocusNavigationStyle,
    /// Trackpad gestures for scrolling layout
    #[serde(default)]
    #[setting(ignore)]
    pub gestures: ScrollingGestureSettings,
}

fn default_scrolling_animate() -> Option<bool> { Some(true) }

impl Default for ScrollingLayoutSettings {
    fn default() -> Self {
        Self {
            base: BaseLayoutSettings::default(),
            animate: Some(true),
            column_width_ratio: default_scrolling_column_width_ratio(),
            preset_column_widths: default_scrolling_preset_column_widths(),
            preserve_window_sizes: true,
            expand_single_column: false,
            min_column_width_ratio: default_scrolling_min_column_width_ratio(),
            max_column_width_ratio: default_scrolling_max_column_width_ratio(),
            per_display: HashMap::default(),
            alignment: ScrollingAlignment::default(),
            focus_navigation_style: ScrollingFocusNavigationStyle::default(),
            gestures: ScrollingGestureSettings::default(),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default)]
#[serde(deny_unknown_fields)]
pub struct ScrollingWidthOverride {
    pub column_width_ratio: Option<f64>,
    pub min_column_width_ratio: Option<f64>,
    pub max_column_width_ratio: Option<f64>,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum MasterStackSide {
    #[default]
    Left,
    Right,
    Top,
    Bottom,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum ScrollingAlignment {
    Left,
    #[default]
    Center,
    Right,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum ScrollingFocusNavigationStyle {
    #[default]
    Niri,
    Anchored,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct MasterStackSettings {
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Fraction of space reserved for the master area (0.05..0.95)
    #[serde(default = "default_master_stack_ratio")]
    #[setting(label = "Master width", custom)]
    pub master_ratio: f64,
    /// Number of windows kept in the master area (>= 1)
    #[serde(default = "default_master_stack_count")]
    #[setting(label = "Master windows")]
    pub master_count: usize,
    #[serde(default)]
    #[setting(label = "Master side", choices)]
    pub master_side: MasterStackSide,
    /// Where new windows are inserted when the master area is already full
    #[serde(default = "default_master_stack_new_window_placement")]
    #[setting(label = "New windows", choices)]
    pub new_window_placement: MasterStackNewWindowPlacement,
    /// Orientation arrangement for the master area (override default derived from master_side)
    #[serde(default)]
    #[setting(label = "Master arrangement", custom)]
    pub master_arrangement: Option<crate::layout_engine::Orientation>,
    /// Orientation arrangement for the stack area (override default derived from master_side)
    #[serde(default)]
    #[setting(label = "Stack arrangement", custom)]
    pub stack_arrangement: Option<crate::layout_engine::Orientation>,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum MasterStackNewWindowPlacement {
    Master,
    Stack,
    Focused,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, ConfigSchema)]
#[serde(rename_all = "snake_case")]
pub struct ScrollingGestureSettings {
    /// Enable continuous horizontal viewport gestures
    #[serde(default)]
    #[setting(order = 0)]
    pub enabled: bool,
    /// Legacy value accepted for compatibility; scrolling animation controls gesture release.
    #[serde(default, skip_serializing)]
    #[setting(ignore)]
    pub animate: Option<bool>,
    /// Invert horizontal direction (swap left/right)
    #[serde(default)]
    #[setting(label = "Invert horizontal direction", order = 1)]
    pub invert_horizontal: bool,
    /// Maximum absolute Y delta allowed for the gesture to count as horizontal
    #[serde(default = "default_swipe_vertical_tolerance")]
    #[setting(order = 5)]
    pub vertical_tolerance: f64,
    /// Number of fingers required for scroll gesture
    #[serde(default = "default_swipe_fingers")]
    #[setting(order = 2)]
    pub fingers: usize,
    /// Retained for config compatibility; continuous scrolling uses a small intent dead zone
    #[deprecated(since = "0.6.3")]
    #[serde(default = "default_distance_pct")]
    #[setting(ignore)]
    pub distance_pct: f64,
    /// If true, scrolling past the end of the strip will trigger a workspace switch
    #[serde(default)]
    #[setting(label = "Continue into workspace swipe", order = 3)]
    pub propagate_to_workspace_swipe: bool,
    /// Edge travel in working-area widths required on release for one workspace switch.
    /// Measured directly as a fraction of the working-area width.
    #[serde(default = "default_overscroll_threshold")]
    #[setting(label = "Workspace switch threshold (%)", scale = 100.0, order = 6)]
    pub workspace_switch_threshold: f64,
}

impl Default for ScrollingGestureSettings {
    #[allow(deprecated)]
    fn default() -> Self {
        Self {
            enabled: false,
            animate: None,
            invert_horizontal: false,
            vertical_tolerance: default_swipe_vertical_tolerance(),
            fingers: default_swipe_fingers(),
            distance_pct: default_distance_pct(),
            propagate_to_workspace_swipe: false,
            workspace_switch_threshold: default_overscroll_threshold(),
        }
    }
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum StackDefaultOrientation {
    Perpendicular,
    Same,
    Horizontal,
    Vertical,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct StackSettings {
    #[serde(flatten)]
    #[setting(ignore)]
    pub base: BaseLayoutSettings,
    /// Stack offset - how much each stacked window is offset (in pixels)
    /// With the enhanced stacking system, this creates meaningful visible edges
    /// for each window in the stack while the focused window remains fully visible.
    /// Recommended values: 30-50 pixels for good visibility.
    #[serde(default = "default_stack_offset")]
    #[setting(label = "Window offset (points)", aliases = "stack offset overlap")]
    pub stack_offset: f64,

    /// Default orientation behavior when stacking windows.
    /// Options:
    /// - "perpendicular" (default): choose the perpendicular orientation to the parent layout
    /// - "same": use the same orientation as the parent layout
    /// - "horizontal"/"vertical": explicitly use a specific orientation
    #[serde(default = "default_stack_orientation")]
    #[setting(label = "Orientation", choices)]
    pub default_orientation: StackDefaultOrientation,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default)]
#[serde(deny_unknown_fields)]
pub struct GapSettings {
    #[serde(default)]
    pub outer: OuterGaps,
    #[serde(default)]
    pub inner: InnerGaps,
    #[serde(default)]
    pub per_display: HashMap<String, GapOverride>,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct OuterGaps {
    #[serde(default)]
    #[setting(label = "Top", custom)]
    pub top: f64,
    #[serde(default)]
    #[setting(label = "Left", custom)]
    pub left: f64,
    #[serde(default)]
    #[setting(label = "Bottom", custom)]
    pub bottom: f64,
    #[serde(default)]
    #[setting(label = "Right", custom)]
    pub right: f64,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default, ConfigSchema)]
#[serde(deny_unknown_fields)]
pub struct InnerGaps {
    #[serde(default)]
    #[setting(label = "Horizontal", custom)]
    pub horizontal: f64,
    #[serde(default)]
    #[setting(label = "Vertical", custom)]
    pub vertical: f64,
}

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Default)]
#[serde(deny_unknown_fields)]
pub struct GapOverride {
    #[serde(default)]
    pub outer: Option<OuterGaps>,
    #[serde(default)]
    pub inner: Option<InnerGaps>,
}

impl Default for StackSettings {
    fn default() -> Self {
        Self {
            base: BaseLayoutSettings::default(),
            stack_offset: default_stack_offset(),
            default_orientation: default_stack_orientation(),
        }
    }
}

impl Default for MasterStackSettings {
    fn default() -> Self {
        Self {
            base: BaseLayoutSettings::default(),
            master_ratio: default_master_stack_ratio(),
            master_count: default_master_stack_count(),
            master_side: MasterStackSide::Left,
            new_window_placement: default_master_stack_new_window_placement(),
            master_arrangement: None,
            stack_arrangement: None,
        }
    }
}

impl Settings {
    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        if self.animation_duration < 0.0 {
            issues.push(format!(
                "animation_duration must be non-negative, got {}",
                self.animation_duration
            ));
        }

        if self.animation_fps <= 0.0 {
            issues.push(format!(
                "animation_fps must be positive, got {}",
                self.animation_fps
            ));
        }

        issues.extend(self.layout.validate());
        issues.extend(self.ui.stack_line.validate());

        if self.space_switch_animation.enabled && self.space_switch_animation.duration_ms == 0 {
            issues.push(
                "space_switch_animation.duration_ms must be positive when enabled (0 would \
                 hand the animation back to Dock)"
                    .to_string(),
            );
        }
        if let Easing::Bezier([x1, _, x2, _]) = self.space_switch_animation.easing
            && !((0.0..=1.0).contains(&x1) && (0.0..=1.0).contains(&x2))
        {
            issues.push(format!(
                "space_switch_animation.easing control points need x1 and x2 within 0..=1, got \
                 {x1} and {x2}"
            ));
        }

        if !(0.10..=0.45).contains(&self.drag_drop.drop_zone_fraction) {
            issues.push(format!(
                "drag_drop.drop_zone_fraction must be between 0.10 and 0.45, got {}",
                self.drag_drop.drop_zone_fraction
            ));
        }

        if self.gestures.swipe_vertical_tolerance < 0.0 {
            issues.push(format!(
                "gestures.swipe_vertical_tolerance must be non-negative, got {}",
                self.gestures.swipe_vertical_tolerance
            ));
        }

        issues
    }
}

impl LayoutSettings {
    pub fn base_for(&self, mode: LayoutMode) -> &BaseLayoutSettings {
        match mode {
            LayoutMode::Traditional => &self.traditional.base,
            LayoutMode::Bsp => &self.bsp.base,
            LayoutMode::Stack => &self.stack.base,
            LayoutMode::MasterStack => &self.master_stack.base,
            LayoutMode::Scrolling => &self.scrolling.base,
            LayoutMode::Floating => &self.base,
        }
    }

    pub fn window_insertion_point_for(&self, mode: LayoutMode) -> WindowInsertionPoint {
        self.base_for(mode)
            .window_insertion_point
            .or(self.base.window_insertion_point)
            .unwrap_or_default()
    }

    pub fn resolved_base_for(&self, mode: LayoutMode) -> BaseLayoutSettings {
        BaseLayoutSettings {
            window_insertion_point: Some(self.window_insertion_point_for(mode)),
        }
    }

    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        issues.extend(self.stack.validate());

        issues.extend(self.master_stack.validate());

        issues.extend(self.gaps.validate());

        issues.extend(self.scrolling.validate());

        issues
    }
}

impl ScrollingLayoutSettings {
    pub fn widths_for_display(&self, display_uuid: Option<&str>) -> (f64, f64, f64) {
        let override_ = display_uuid.and_then(|uuid| self.per_display.get(uuid));
        (
            override_.and_then(|o| o.column_width_ratio).unwrap_or(self.column_width_ratio),
            override_
                .and_then(|o| o.min_column_width_ratio)
                .unwrap_or(self.min_column_width_ratio),
            override_
                .and_then(|o| o.max_column_width_ratio)
                .unwrap_or(self.max_column_width_ratio),
        )
    }

    pub fn effective_for_display(&self, display_uuid: Option<&str>) -> Self {
        let mut resolved = self.clone();
        (
            resolved.column_width_ratio,
            resolved.min_column_width_ratio,
            resolved.max_column_width_ratio,
        ) = self.widths_for_display(display_uuid);
        resolved.per_display.clear();
        resolved
    }

    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();
        Self::validate_widths("layout.scrolling", self.widths_for_display(None), &mut issues);
        for uuid in self.per_display.keys() {
            Self::validate_widths(
                &format!("layout.scrolling.per_display[{uuid}]"),
                self.widths_for_display(Some(uuid)),
                &mut issues,
            );
        }

        if self.gestures.vertical_tolerance < 0.0 {
            issues.push(format!(
                "layout.scrolling.gestures.vertical_tolerance must be non-negative, got {}",
                self.gestures.vertical_tolerance
            ));
        }

        issues
    }

    fn validate_widths(path: &str, (ratio, min, max): (f64, f64, f64), issues: &mut Vec<String>) {
        if !(0.0..=1.0).contains(&ratio) {
            issues.push(format!(
                "{path}.column_width_ratio must be between 0.0 and 1.0, got {ratio}",
            ));
        }
        if !(0.0..=1.0).contains(&min) {
            issues.push(format!(
                "{path}.min_column_width_ratio must be between 0.0 and 1.0, got {min}",
            ));
        }
        if !(0.0..=1.0).contains(&max) {
            issues.push(format!(
                "{path}.max_column_width_ratio must be between 0.0 and 1.0, got {max}",
            ));
        }
        if min > max {
            issues.push(format!(
                "{path}.min_column_width_ratio ({min}) must be <= max_column_width_ratio ({max})",
            ));
        }
        if !(min..=max).contains(&ratio) {
            issues.push(format!(
                "{path}.column_width_ratio ({ratio}) must be within min/max bounds",
            ));
        }
    }
}

impl StackSettings {
    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        if self.stack_offset < 0.0 {
            issues.push(format!(
                "stack_offset must be non-negative, got {}",
                self.stack_offset
            ));
        }

        issues
    }
}

impl MasterStackSettings {
    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        if !(0.05..=0.95).contains(&self.master_ratio) {
            issues.push(format!(
                "master_stack.master_ratio must be between 0.05 and 0.95, got {}",
                self.master_ratio
            ));
        }

        if self.master_count == 0 {
            issues.push("master_stack.master_count must be at least 1".to_string());
        }

        issues
    }
}

impl GapSettings {
    pub fn validate(&self) -> Vec<String> {
        let mut issues = Vec::new();

        issues.extend(self.outer.validate());

        issues.extend(self.inner.validate());

        for (uuid, overrides) in &self.per_display {
            if let Some(outer) = &overrides.outer {
                for issue in outer.validate() {
                    issues.push(format!("per_display[{uuid}] {issue}"));
                }
            }
            if let Some(inner) = &overrides.inner {
                for issue in inner.validate() {
                    issues.push(format!("per_display[{uuid}] {issue}"));
                }
            }
        }

        issues
    }

    pub fn effective_for_display(&self, display_uuid: Option<&str>) -> GapSettings {
        let mut resolved = GapSettings {
            outer: self.outer.clone(),
            inner: self.inner.clone(),
            per_display: HashMap::default(),
        };
        if let Some(uuid) = display_uuid {
            if let Some(overrides) = self.per_display.get(uuid) {
                if let Some(outer_override) = &overrides.outer {
                    resolved.outer = outer_override.clone();
                }
                if let Some(inner_override) = &overrides.inner {
                    resolved.inner = inner_override.clone();
                }
            }
        }
        resolved
    }
}

impl OuterGaps {
    pub fn validate(&self) -> Vec<String> {
        [
            ("top", self.top),
            ("left", self.left),
            ("bottom", self.bottom),
            ("right", self.right),
        ]
        .into_iter()
        .filter(|(_, value)| *value < 0.0)
        .map(|(name, value)| format!("outer.{name} gap must be non-negative, got {value}"))
        .collect()
    }
}

impl InnerGaps {
    pub fn validate(&self) -> Vec<String> {
        [("horizontal", self.horizontal), ("vertical", self.vertical)]
            .into_iter()
            .filter(|(_, value)| *value < 0.0)
            .map(|(name, value)| format!("inner.{name} gap must be non-negative, got {value}"))
            .collect()
    }
}

fn yes() -> bool { true }

fn no() -> bool { false }

/// DockDoor Pro, the dock this was built against. Its plain DockDoor sibling
/// only adds previews to Apple's Dock and draws nothing to keep clear of.
fn default_external_docks() -> Vec<String> { vec!["com.ejbills.DockDoorPro".to_string()] }

fn default_stack_offset() -> f64 { 40.0 }

pub fn default_stack_orientation() -> StackDefaultOrientation {
    StackDefaultOrientation::Perpendicular
}

fn default_master_stack_new_window_placement() -> MasterStackNewWindowPlacement {
    MasterStackNewWindowPlacement::Master
}

fn default_animation_duration() -> f64 { 0.3 }

fn default_animation_fps() -> f64 { 100.0 }

fn default_layout_folder() -> PathBuf { PathBuf::from("~/.config/rift/layouts") }

fn default_workspace_count() -> usize { 4 }

fn default_workspace_names() -> Vec<String> {
    vec![
        "Main".to_string(),
        "Development".to_string(),
        "Communication".to_string(),
        "Utilities".to_string(),
    ]
}

// Interpreted as normalized fraction when <= 1.0. If > 1.0 and <= 100.0,
// it is treated as a percentage (e.g. 40.0 -> 0.40).
fn default_swipe_vertical_tolerance() -> f64 { 0.4 }
fn default_swipe_fingers() -> usize { 3 }
fn default_distance_pct() -> f64 { 0.08 }
fn default_overscroll_threshold() -> f64 { 0.55 }

#[derive(Serialize, Deserialize, Debug, PartialEq, Clone, Copy, Default, ConfigEnum)]
#[serde(rename_all = "snake_case")]
pub enum HapticPattern {
    Generic,
    Alignment,
    #[default]
    LevelChange,
}

impl ConfigSource {
    pub fn keymap(&self, mode: &str) -> Option<&BTreeMap<String, WmCommand>> {
        if mode == "default" {
            Some(&self.keys)
        } else {
            self.binding_modes.get(mode)
        }
    }

    pub fn keymap_mut(&mut self, mode: &str) -> Result<&mut BTreeMap<String, WmCommand>, String> {
        if mode == "default" {
            Ok(&mut self.keys)
        } else {
            self.binding_modes.get_mut(mode).ok_or_else(|| "Keymap no longer exists".into())
        }
    }

    /// The hotkey a binding key triggers, with this source's modifier combinations.
    pub fn hotkey(&self, key: &str) -> Option<Hotkey> {
        Config::binding_hotkey(key, &self.modifier_combinations).map(|(_, hotkey)| hotkey)
    }

    pub fn validate_overview_shortcut(
        &self,
        action: OverviewCommand,
        old: Option<&str>,
        new: Option<&str>,
    ) -> Result<(), String> {
        let settings = &self.settings.ui.mission_control;
        let keys = settings.keymap();
        if !settings.enabled || old.is_some_and(|key| keys.get(key) != Some(&action)) {
            return Err("Overview shortcuts changed elsewhere; try again".into());
        }
        if let Some(key) = new {
            let hotkey =
                self.hotkey(key).ok_or_else(|| format!("“{key}” is not a valid shortcut"))?;
            if let Some(other) = keys.keys().find(|other| {
                Some(other.as_str()) != old
                    && self.hotkey(other).is_some_and(|other| other.overlaps(&hotkey))
            }) {
                return Err(format!("“{other}” already uses this shortcut in Overview"));
            }
        }
        Ok(())
    }

    pub fn edit_overview_shortcut(
        &mut self,
        action: OverviewCommand,
        old: Option<&str>,
        new: Option<String>,
    ) -> Result<(), String> {
        self.validate_overview_shortcut(action, old, new.as_deref())?;
        if let (Some(old), Some(new)) = (old, &new)
            && self.hotkey(old) == self.hotkey(new)
        {
            return Ok(());
        }
        let settings = &mut self.settings.ui.mission_control;
        if settings.keys.is_none() {
            settings.keys = Some(settings.keymap().clone());
        }
        let keys = settings.keys.as_mut().unwrap();
        if let Some(old) = old {
            keys.remove(old);
        }
        if let Some(key) = new {
            keys.insert(key, action);
        }
        Ok(())
    }

    /// The binding in `mode`, other than `except`, that the keys of `key` would also trigger.
    pub fn conflicting_binding(
        &self,
        mode: &str,
        key: &str,
        except: Option<&str>,
    ) -> Option<(&String, &WmCommand)> {
        let hotkey = self.hotkey(key)?;
        self.keymap(mode)?.iter().find(|(other, _)| {
            Some(other.as_str()) != except
                && self.hotkey(other).is_some_and(|other| other.overlaps(&hotkey))
        })
    }

    /// Binds `key` in `mode`, replacing the binding at `old`. Never overwrites another
    /// shortcut, and fails if `old` no longer holds `expected`, such as after a reload.
    pub fn bind(
        &mut self,
        mode: &str,
        old: Option<(&str, &WmCommand)>,
        key: String,
        command: WmCommand,
    ) -> Result<(), String> {
        if self.hotkey(&key).is_none() {
            return Err(format!("“{key}” is not a valid shortcut"));
        }
        if let Some((other, _)) = self.conflicting_binding(mode, &key, old.map(|(old, _)| old)) {
            return Err(format!("“{other}” already uses this shortcut"));
        }
        let bindings = self.keymap_mut(mode)?;
        if let Some((old, expected)) = old {
            if bindings.get(old) != Some(expected) {
                return Err("This shortcut changed elsewhere; try again".into());
            }
            bindings.remove(old);
        }
        bindings.insert(key, command);
        Ok(())
    }

    /// Replace exactly the conflicts the user reviewed, as one source transaction.
    /// Validate the entire snapshot before touching any binding, including `old`.
    pub fn bind_replacing(
        &mut self,
        mode: &str,
        old: Option<(&str, &WmCommand)>,
        key: String,
        command: WmCommand,
        expected_conflicts: &[(String, WmCommand)],
    ) -> Result<(), String> {
        let hotkey = self.hotkey(&key).ok_or_else(|| format!("“{key}” is not a valid shortcut"))?;
        let bindings = self.keymap(mode).ok_or("Shortcut mode no longer exists")?;
        if let Some((old, expected)) = old {
            if bindings.get(old) != Some(expected) {
                return Err("This shortcut changed elsewhere; try again".into());
            }
        }
        let conflicts: Vec<_> = bindings
            .iter()
            .filter(|(other, _)| {
                Some(other.as_str()) != old.map(|(old, _)| old)
                    && self.hotkey(other).is_some_and(|other| other.overlaps(&hotkey))
            })
            .map(|(key, command)| (key.clone(), command.clone()))
            .collect();
        if conflicts != expected_conflicts {
            return Err(
                "The conflicting shortcuts changed elsewhere. Record the keys again.".into(),
            );
        }
        let bindings = self.keymap_mut(mode)?;
        for (key, _) in expected_conflicts {
            bindings.remove(key);
        }
        if let Some((old, _)) = old {
            bindings.remove(old);
        }
        bindings.insert(key, command);
        Ok(())
    }

    fn check_keymap_name(&self, name: &str, old: Option<&str>) -> Result<(), String> {
        if name.is_empty()
            || name == "default"
            || self.binding_modes.contains_key(name) && old != Some(name)
        {
            Err("Choose a unique keymap name".into())
        } else {
            Ok(())
        }
    }

    pub fn create_keymap(&mut self, name: String) -> Result<(), String> {
        self.check_keymap_name(&name, None)?;
        self.binding_modes.insert(name, Default::default());
        Ok(())
    }

    pub fn rename_keymap(&mut self, old: &str, name: String) -> Result<(), String> {
        self.check_keymap_name(&name, Some(old))?;
        let bindings = self.binding_modes.remove(old).ok_or("Mode no longer exists")?;
        self.binding_modes.insert(name.clone(), bindings);
        self.rewrite_keymap_references(old, &name);
        Ok(())
    }

    pub fn delete_keymap(&mut self, name: &str) -> Result<(), String> {
        self.binding_modes.remove(name).ok_or("Mode no longer exists")?;
        self.rewrite_keymap_references(name, "default");
        Ok(())
    }

    fn rewrite_keymap_references(&mut self, old: &str, target: &str) {
        use rift_protocol::ReactorCommand;

        use crate::actor::reactor::Command;
        use crate::actor::wm_controller::WmCmd;
        fn rewrite(command: &mut WmCommand, old: &str, target: &str) {
            match command {
                WmCommand::Wm(WmCmd::BindingMode(mode))
                | WmCommand::ReactorCommand(Command::Reactor(ReactorCommand::BindingMode(mode)))
                    if mode == old =>
                {
                    target.clone_into(mode)
                }
                WmCommand::Sequence(commands) => {
                    commands.iter_mut().for_each(|command| rewrite(command, old, target))
                }
                _ => {}
            }
        }
        for command in self
            .keys
            .values_mut()
            .chain(self.binding_modes.values_mut().flat_map(|map| map.values_mut()))
        {
            rewrite(command, old, target);
        }
    }
}
