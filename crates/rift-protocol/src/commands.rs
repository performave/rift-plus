use std::path::PathBuf;

use serde::de::Error as DeError;
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;

use crate::{
    Direction, DisplaySelector, LayoutMode, MirrorAxis, ResizeOrientation, RestoreScope,
    RestoreSource, RotateDegrees, WindowId, WorkspaceSelector,
};

/// Editable argument types shared by command discovery and native settings.
#[derive(Clone, Debug, PartialEq)]
pub enum CommandArgument {
    Direction(Direction),
    Orientation(ResizeOrientation),
    Workspace(WorkspaceSelector),
    WorkspaceIndex(usize),
    Display(DisplaySelector),
    Layout(LayoutMode),
    Keymap(String),
    Number(f64),
    Integer(i32),
    Backwards(bool),
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FloatingWindowSizePreset {
    Smart,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum FloatingWindowSize {
    Dimensions { w: f64, h: f64 },
    Preset(FloatingWindowSizePreset),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ToggleWindowFloatingOptions {
    #[serde(default)]
    pub center: bool,
    #[serde(default)]
    pub size: Option<FloatingWindowSize>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize, rift_config_derive::CommandCatalog)]
#[serde(rename_all = "snake_case")]
#[command(
    group = 0,
    defaults(
        Direction = "Direction::Left",
        ResizeOrientation = "ResizeOrientation::Smart",
        LayoutMode = "LayoutMode::Traditional"
    )
)]
pub enum LayoutCommand {
    #[command(group = 1, label = "Focus next window", order = 13)]
    NextWindow,
    #[command(group = 1, label = "Focus previous window", order = 14)]
    PrevWindow,
    #[command(group = 1, label = "Focus window", order = 12)]
    MoveFocus(#[serde(rename = "direction")] Direction),
    #[command(group = 1, label = "Focus parent", order = 15)]
    Ascend,
    #[command(group = 1, label = "Focus child", order = 16)]
    Descend,
    #[command(label = "Move window", order = 0)]
    MoveNode(Direction),
    #[command(order = 1)]
    JoinWindow(Direction),
    #[command(order = 2)]
    ConsumeOrExpelWindow(Direction),
    #[command(group = 4, order = 17)]
    ToggleStack,
    #[command(group = 4, order = 18)]
    ToggleOrientation,
    #[command(group = 4, order = 19)]
    Balance,
    #[command(group = 4, order = 62, sample = "Self::Rotate(RotateDegrees::Ninety)")]
    Rotate(RotateDegrees),
    #[command(group = 4, order = 63, sample = "Self::Mirror(MirrorAxis::X)")]
    Mirror(MirrorAxis),
    #[command(group = 4, order = 20)]
    UnjoinWindows,
    #[command(order = 4)]
    ToggleFocusFloating,
    #[command(label = "Toggle floating", order = 3)]
    ToggleWindowFloating,
    #[command(skip, alias = "ToggleWindowFloating")]
    ToggleWindowFloatingWithOptions(ToggleWindowFloatingOptions),
    #[command(order = 5)]
    ToggleFullscreen,
    #[command(label = "Fullscreen within gaps", order = 6)]
    ToggleFullscreenWithinGaps,
    #[command(label = "Grow window", order = 7)]
    ResizeWindowGrow(ResizeOrientation),
    #[command(label = "Shrink window", order = 8)]
    ResizeWindowShrink(ResizeOrientation),
    #[command(order = 9, sample = "Self::ResizeWindowBy { amount: 10.0 }")]
    ResizeWindowBy { amount: f64 },
    #[command(
        group = 4,
        label = "Scroll strip by",
        order = 22,
        sample = "Self::ScrollStrip { delta: 100.0 }"
    )]
    ScrollStrip { delta: f64 },
    #[command(group = 4, order = 23)]
    SnapStrip,
    #[command(group = 4, label = "Cycle preset width", order = 24)]
    SwitchPresetColumnWidth {
        #[serde(default)]
        backwards: bool,
    },
    #[command(order = 10)]
    CenterSelection,
    #[command(skip)]
    NextWorkspace(Option<bool>),
    #[command(skip)]
    PrevWorkspace(Option<bool>),
    #[command(skip)]
    SwitchToWorkspace(usize),
    #[command(skip)]
    MoveWindowToWorkspace {
        workspace: WorkspaceSelector,
        follow: bool,
        window_id: Option<u32>,
    },
    #[command(group = 4, label = "Set layout to", order = 21)]
    SetWorkspaceLayout {
        workspace: Option<usize>,
        mode: LayoutMode,
    },
    /// Cycle the active workspace through the given layout modes.
    ///
    /// yabai had no such command either; its users wrote the toggle out as a
    /// shell pipeline that queried the space's current type and picked the
    /// other one. Two modes make that a toggle; more make it a cycle.
    #[command(
        group = 4,
        label = "Toggle workspace layout",
        order = 64,
        sample = "Self::ToggleWorkspaceLayout(vec![LayoutMode::Bsp, LayoutMode::Stack])"
    )]
    ToggleWorkspaceLayout(Vec<LayoutMode>),
    #[command(skip)]
    CreateWorkspace,
    // Settings offers the workspace commands as `WmCmd`s.
    #[command(skip)]
    DestroyWorkspace,
    #[command(skip)]
    SwitchToLastWorkspace,
    #[command(
        label = "Swap specific windows",
        order = 51,
        sample = "Self::SwapWindows(WindowId { pid: 0, idx: 1 }, WindowId { pid: 0, idx: 2 })"
    )]
    SwapWindows(WindowId, WindowId),
    /// Move `window`'s tab to where `target`'s tab sits in their shared stack,
    /// shifting the tabs between them toward the vacated slot.
    #[command(
        label = "Move a stack tab",
        order = 52,
        sample = "Self::MoveStackTab { window: WindowId { pid: 0, idx: 1 }, target: WindowId { pid: 0, idx: 2 } }"
    )]
    MoveStackTab { window: WindowId, target: WindowId },
    #[command(
        group = 4,
        label = "Adjust master ratio by",
        order = 25,
        sample = "Self::AdjustMasterRatio(0.05)"
    )]
    AdjustMasterRatio(f64),
    #[command(
        group = 4,
        label = "Adjust master count by",
        order = 26,
        sample = "Self::AdjustMasterCount { delta: 1 }"
    )]
    AdjustMasterCount { delta: i32 },
    #[command(group = 4, order = 27)]
    PromoteToMaster,
    #[command(group = 4, label = "Swap master and stack", order = 28)]
    SwapMasterStack,
}

#[derive(
    Clone, Debug, Eq, PartialEq, Serialize, Deserialize, rift_config_derive::CommandCatalog,
)]
#[serde(rename_all = "snake_case")]
#[command(defaults(
    Direction = "Direction::Left",
    DisplaySelector = "DisplaySelector::Direction(Direction::Left)"
))]
pub enum ReactorCommand {
    #[command(label = "Open Settings", order = 47)]
    OpenSettings,
    #[command(skip)]
    BindingMode(String),
    #[command(label = "Print layout tree", order = 48)]
    Debug,
    /// Start (`Some(path)`) or stop (`None`) recording a trace of everything
    /// the reactor sees — events and the system's answers — for offline
    /// replay. See `sys::trace`. Settings offers the start, with an empty
    /// path to fill in like `SaveLayout`'s; the same binding without a path
    /// stops it.
    #[command(
        label = "Record a trace to file",
        order = 57,
        sample = "Self::RecordTrace { path: Some(std::path::PathBuf::new()) }"
    )]
    RecordTrace { path: Option<PathBuf> },
    /// Dump the always-on flight recorder — the last minutes of everything
    /// the reactor saw and every thread did — to a file, retroactively. No
    /// `RecordTrace` needs to have been started: reproduce first, dump after.
    #[command(
        label = "Dump flight recorder to file",
        order = 56,
        sample = "Self::DumpTrace { path: std::path::PathBuf::new() }"
    )]
    DumpTrace { path: PathBuf },
    #[command(label = "Serialize state", order = 49)]
    Serialize,
    #[command(
        group = 4,
        label = "Save layout to file",
        order = 54,
        sample = "Self::SaveLayout { path: std::path::PathBuf::new() }"
    )]
    SaveLayout { path: PathBuf },
    /// The layout heartbeat. Writes the same file `SaveLayout` does, without
    /// the log line and the reply: it runs every minute for the life of the
    /// process, and a save nobody asked for should not be heard from. Never
    /// offered in Settings: nobody binds a key to the heartbeat.
    #[command(skip)]
    AutosaveLayout { path: PathBuf },
    #[command(order = 50)]
    SaveAndExit,
    #[command(
        group = 4,
        label = "Restore layout from file",
        order = 55,
        sample = "Self::RestoreLayout { path: std::path::PathBuf::new(), scope: RestoreScope::Workspace, source: RestoreSource::SavedActiveSpace }"
    )]
    RestoreLayout {
        path: PathBuf,
        scope: RestoreScope,
        #[serde(default)]
        source: RestoreSource,
    },
    #[command(group = 2, order = 39)]
    SwitchSpace(Direction),
    /// Switch to a macOS space by its number across every display, in Mission
    /// Control order, 1-based.
    #[command(
        group = 2,
        label = "Switch to space",
        order = 58,
        sample = "Self::SwitchToSpace(1)"
    )]
    SwitchToSpace(usize),
    /// Move a window to a macOS space by its number across every display,
    /// 1-based. Defaults to the focused window. Needs yabai's scripting
    /// addition: macOS 26 has no unprivileged API left that can do this.
    #[command(
        group = 2,
        label = "Move window to space",
        order = 59,
        sample = "Self::MoveWindowToSpace { index: 1, follow: false }"
    )]
    MoveWindowToSpace {
        index: usize,
        #[serde(default)]
        follow: bool,
    },
    /// Create a macOS space after the one under the pointer (or the focused
    /// one, per `space_target`). Scripting addition only.
    #[command(group = 2, order = 60)]
    CreateSpace,
    /// Destroy the macOS space under the pointer (or the focused one, per
    /// `space_target`). Scripting addition only.
    #[command(group = 2, order = 61)]
    DestroySpace,
    /// Put the active macOS space's layout back the way it was when a display
    /// last departed. In spaces mode a desktop rearranged while a display was
    /// away keeps the rearrangement on replug; this undoes that on demand.
    /// Skipped from Settings until the display record is ported (sync port
    /// 9); until then the reactor answers it with an error saying so.
    #[command(skip)]
    RestoreDepartureLayout,
    #[command(skip)]
    ToggleSpaceActivated,
    #[command(
        group = 1,
        label = "Focus specific window",
        order = 53,
        sample = "Self::FocusWindow { window_id: WindowId { pid: 0, idx: 1 }, window_server_id: None }"
    )]
    FocusWindow {
        window_id: WindowId,
        window_server_id: Option<u32>,
    },
    #[command(skip)]
    ShowMissionControlAll,
    #[command(skip)]
    ShowMissionControlCurrent,
    #[command(skip)]
    DismissMissionControl,
    #[command(group = 3, label = "Move pointer to display", order = 38)]
    MoveMouseToDisplay(DisplaySelector),
    #[command(group = 3, order = 35)]
    FocusDisplay(DisplaySelector),
    #[command(skip)]
    CloseWindow { window_server_id: Option<u32> },
    #[command(group = 3, order = 36)]
    MoveWindowToDisplay {
        selector: DisplaySelector,
        window_id: Option<u32>,
    },
    /// Move the active workspace to another display.
    ///
    /// Rift workspaces are display-local, so windows move into the destination
    /// display's workspace at the same ordinal and that workspace becomes active.
    #[command(group = 3, order = 37)]
    MoveWorkspaceToDisplay {
        selector: DisplaySelector,
        /// Continue from the opposite edge when a directional selector has no
        /// display further in that direction.
        #[serde(default)]
        wrap_around: bool,
    },
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MetricsCommand {
    ShowTiming,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ConfigCommand {
    SetAnimate(bool),
    SetAnimationDuration(f64),
    SetAnimationFps(f64),
    SetAnimationEasing(AnimationEasing),
    SetMouseFollowsFocus(bool),
    SetMouseHidesOnFocus(bool),
    SetFocusFollowsMouse(bool),
    SetStackOffset(f64),
    SetOuterGaps {
        top: f64,
        left: f64,
        bottom: f64,
        right: f64,
    },
    SetInnerGaps {
        horizontal: f64,
        vertical: f64,
    },
    SetWorkspaceNames(Vec<String>),
    Set {
        key: String,
        value: Value,
    },
    GetConfig,
    SaveConfig,
    ReloadConfig,
}

#[derive(
    Clone,
    Copy,
    Debug,
    Default,
    Eq,
    PartialEq,
    Serialize,
    Deserialize,
    rift_config_derive::ConfigEnum,
)]
#[serde(rename_all = "snake_case")]
pub enum AnimationEasing {
    #[default]
    EaseInOut,
    Linear,
    EaseInSine,
    EaseOutSine,
    EaseInOutSine,
    EaseInQuad,
    EaseOutQuad,
    EaseInOutQuad,
    EaseInCubic,
    EaseOutCubic,
    EaseInOutCubic,
    EaseInQuart,
    EaseOutQuart,
    EaseInOutQuart,
    EaseInQuint,
    EaseOutQuint,
    EaseInOutQuint,
    EaseInExpo,
    EaseOutExpo,
    EaseInOutExpo,
    EaseInCirc,
    EaseOutCirc,
    EaseInOutCirc,
}

#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RiftCommand {
    Layout(LayoutCommand),
    Metrics(MetricsCommand),
    Reactor(ReactorCommand),
    Config(ConfigCommand),
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum TypedRiftCommand {
    Layout(LayoutCommand),
    Metrics(MetricsCommand),
    Reactor(ReactorCommand),
    Config(ConfigCommand),
}

#[derive(Deserialize)]
enum LegacyCommand {
    #[serde(alias = "reactor")]
    Reactor(LegacyReactorCommand),
    #[serde(alias = "config")]
    Config(ConfigCommand),
}

#[derive(Deserialize)]
#[serde(untagged)]
enum LegacyReactorCommand {
    Layout(LayoutCommand),
    Metrics(MetricsCommand),
    Reactor(ReactorCommand),
}

impl From<TypedRiftCommand> for RiftCommand {
    fn from(command: TypedRiftCommand) -> Self {
        match command {
            TypedRiftCommand::Layout(command) => Self::Layout(command),
            TypedRiftCommand::Metrics(command) => Self::Metrics(command),
            TypedRiftCommand::Reactor(command) => Self::Reactor(command),
            TypedRiftCommand::Config(command) => Self::Config(command),
        }
    }
}

impl<'de> Deserialize<'de> for RiftCommand {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where D: Deserializer<'de> {
        #[derive(Deserialize)]
        #[serde(untagged)]
        enum CommandInput {
            Typed(TypedRiftCommand),
            LegacyJson(String),
        }

        match CommandInput::deserialize(deserializer)? {
            CommandInput::Typed(command) => Ok(command.into()),
            CommandInput::LegacyJson(command) => decode_legacy_command(&command),
        }
    }
}

fn decode_legacy_command<E>(command: &str) -> Result<RiftCommand, E>
where E: DeError {
    match serde_json::from_str::<LegacyCommand>(command)
        .map_err(|error| E::custom(format!("invalid legacy command JSON: {error}")))?
    {
        LegacyCommand::Config(command) => Ok(RiftCommand::Config(command)),
        LegacyCommand::Reactor(LegacyReactorCommand::Layout(command)) => {
            Ok(RiftCommand::Layout(command))
        }
        LegacyCommand::Reactor(LegacyReactorCommand::Metrics(command)) => {
            Ok(RiftCommand::Metrics(command))
        }
        LegacyCommand::Reactor(LegacyReactorCommand::Reactor(command)) => {
            Ok(RiftCommand::Reactor(command))
        }
    }
}
