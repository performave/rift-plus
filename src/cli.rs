use std::io::{self, Write};
use std::path::PathBuf;
use std::process::{self};

use clap::{Args, Subcommand, ValueEnum};
use rift_protocol::{EventKind, RiftRequest, RiftResponse};
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::Value;

use crate::actor::app::WindowId as InternalWindowId;
use crate::actor::reactor::{self, DisplaySelector};
use crate::common::config::{LayoutMode, WorkspaceSelector};
use crate::ipc::RiftMachClient;
use crate::layout_engine as layout;
use crate::sys::window_server::WindowServerId;

enum CliCommand {
    Reactor(reactor::Command),
    Config(crate::common::config::ConfigCommand),
}

/// The subcommands that talk to a running rift over IPC.
///
/// Both binaries expose this same tree: `rift query …` and `rift-cli query …`
/// parse to the same values and run the same code.
#[derive(Subcommand)]
pub enum ClientCommand {
    /// Report whether rift, its launchd service and the scripting addition are healthy
    Status {
        /// Print the report as JSON
        #[arg(long)]
        json: bool,
    },
    /// Open Rift’s native Settings window
    Settings,
    /// Query information from rift
    Query {
        #[command(subcommand)]
        query: QueryCommands,
    },
    /// Execute commands in rift
    Execute {
        #[command(subcommand)]
        command: ExecuteCommands,
    },
    /// Event subscription commands
    Subscribe {
        #[command(subcommand)]
        subscribe: SubscribeCommands,
    },
}

#[derive(Subcommand)]
pub enum QueryCommands {
    /// List virtual workspaces (optionally for a specific MacOS space)
    Workspaces {
        #[arg(long)]
        space_id: Option<u64>,
    },
    /// List windows (optionally filtered by space)
    Windows {
        #[arg(long)]
        space_id: Option<u64>,
    },
    /// List connected displays
    Displays,
    /// Get information about a specific window
    Window { window_id: String },
    /// List running applications
    Applications,
    /// Get layout state and normalized container tree for a space
    Layout {
        /// macOS space ID; defaults to the active display space
        #[arg(long)]
        space_id: Option<u64>,
        /// Virtual workspace index; defaults to the active workspace
        #[arg(long)]
        workspace_id: Option<usize>,
    },
    /// Get workspace layout-engine mode(s)
    WorkspaceLayout {
        #[arg(long)]
        space_id: Option<u64>,
        #[arg(long)]
        workspace_id: Option<usize>,
    },
    /// Get the active binding mode name
    BindingMode,
    /// Get performance metrics
    Metrics,
}

#[derive(Subcommand)]
pub enum ExecuteCommands {
    /// Switch to a configured binding mode (use default to reset)
    BindingMode { mode: String },
    /// Window management commands
    Window {
        #[command(subcommand)]
        window_cmd: WindowCommands,
    },
    /// Virtual workspace commands
    Workspace {
        #[command(subcommand)]
        workspace_cmd: WorkspaceCommands,
    },
    /// Layout commands
    Layout {
        #[command(subcommand)]
        layout_cmd: LayoutCommands,
    },
    /// Configuration management commands
    Config {
        #[command(subcommand)]
        config_cmd: ConfigCommands,
    },
    /// Mission control commands
    MissionControl {
        #[command(subcommand)]
        mission_cmd: MissionControlCommands,
    },
    /// Display/mouse commands
    Display {
        #[command(subcommand)]
        display_cmd: DisplayCommands,
    },
    /// macOS space commands (Mission Control spaces, not virtual workspaces)
    Space {
        #[command(subcommand)]
        space_cmd: SpaceCommands,
    },
    /// Save the master file and exit Rift
    SaveAndExit,
    /// Save Rift's current layout state without exiting
    ///
    /// Use --master instead of PATH to update Rift's master file.
    SaveLayout {
        #[command(flatten)]
        file: LayoutFileSelection,
    },
    /// Restore a layout file to the current workspace, macOS Space, or every display
    ///
    /// Use --master instead of PATH to load Rift's master file.
    LoadLayout {
        #[command(flatten)]
        file: LayoutFileSelection,
        /// Restore one workspace, the current macOS Space, or the current Space of every display.
        #[arg(long, value_enum, default_value_t = CliRestoreScope::Workspace)]
        scope: CliRestoreScope,
    },
    /// Print layout tree debugging output in the running rift instance
    Debug,
    /// Record a trace of everything rift sees, for offline replay (see `tests/traces`)
    Trace {
        #[command(subcommand)]
        trace_cmd: TraceCommands,
    },
    /// Serialize and print runtime state
    Serialize,
    /// this command is deprecated, use `rift execute space toggle-activated`
    #[deprecated]
    ToggleSpaceActivated,
    /// Show timing metrics
    ShowTiming,
}

#[derive(Subcommand)]
pub enum WindowCommands {
    /// Focus the next window
    Next,
    /// Focus the previous window
    Prev,
    /// Focus a window by direction or by a specific window ID
    Focus {
        /// Direction to focus (left, right, up, down)
        direction: Option<String>,
        /// Rift window ID as JSON (`{"pid":123,"idx":456}`) or debug text
        #[arg(long, conflicts_with = "direction")]
        window_id: Option<String>,
        /// Optional macOS window server ID for the target window
        #[arg(long, requires = "window_id")]
        window_server_id: Option<String>,
    },
    /// Toggle window floating state
    ToggleFloat,
    /// Toggle fullscreen mode (fills the whole screen, ignores outer gaps)
    ToggleFullscreen,
    /// Toggle fullscreen within configured outer gaps (respects outer gaps / fills tiling area)
    ToggleFullscreenWithinGaps,
    /// Grow the current window size (increments by ~5%).
    ResizeGrow {
        /// Axis to resize; smart chooses the nearest applicable split.
        #[arg(long, value_enum, default_value_t = CliResizeOrientation::Horizontal)]
        orientation: CliResizeOrientation,
    },
    /// Shrink the current window size (decrements by ~5%).
    ResizeShrink {
        /// Axis to resize; smart chooses the nearest applicable split.
        #[arg(long, value_enum, default_value_t = CliResizeOrientation::Horizontal)]
        orientation: CliResizeOrientation,
    },
    /// Resize the selected window by a fractional amount.
    /// - Pass a signed floating value: positive to grow, negative to shrink.
    /// - The value is a fraction of the current size (e.g. `0.05` = 5%).
    /// Examples:
    ///   rift execute window resize-by --amount 0.05    # grow by 5%
    ///   rift execute window resize-by --amount -0.10   # shrink by 10%
    ResizeBy { amount: f64 },
    /// Close a window as if Command-W was pressed
    Close {
        /// Optional window server ID; defaults to the focused window
        #[arg(long, visible_alias = "window-server-id")]
        window_id: Option<String>,
    },
}

#[derive(Subcommand, Debug)]
pub enum TraceCommands {
    /// Start recording to PATH (a `.trace` file)
    Start { path: PathBuf },
    /// Stop recording
    Stop,
    /// Dump the always-on flight recorder (the last minutes of everything
    /// rift saw and did) to PATH — retroactively, no Start needed
    Dump { path: PathBuf },
}

#[derive(Debug, Clone, Copy, ValueEnum)]
pub enum CliRestoreScope {
    Workspace,
    Space,
    Displays,
}

#[derive(Debug, Clone, Copy, ValueEnum)]
pub enum CliResizeOrientation {
    Horizontal,
    Vertical,
    Smart,
}

impl From<CliResizeOrientation> for crate::layout_engine::ResizeOrientation {
    fn from(value: CliResizeOrientation) -> Self {
        match value {
            CliResizeOrientation::Horizontal => Self::Horizontal,
            CliResizeOrientation::Vertical => Self::Vertical,
            CliResizeOrientation::Smart => Self::Smart,
        }
    }
}

#[derive(Debug, Clone, Args)]
#[group(required = true, multiple = false)]
pub struct LayoutFileSelection {
    /// Layout file path.
    #[arg(value_name = "PATH")]
    path: Option<PathBuf>,
    /// Use Rift's master file (~/.rift/layout.ron).
    #[arg(long)]
    master: bool,
}

#[derive(Subcommand)]
pub enum SpaceCommands {
    /// Toggle whether rift manages the current macOS space
    ToggleActivated,
    /// Switch to a macOS space by number (1-based), instantly and without the slide animation
    SwitchTo { index: usize },
    /// Move the focused window to a macOS space by number (1-based). Needs the scripting addition (`rift sa load`)
    MoveWindow {
        index: usize,
        /// Switch to the destination space after moving the window.
        #[arg(long)]
        follow: bool,
    },
    /// Create a space on the active display. Needs the scripting addition (`rift sa load`)
    Create,
    /// Destroy the active space. Needs the scripting addition (`rift sa load`)
    Destroy,
    /// Put the active space's layout back the way it was when a display last departed
    RestoreDeparture,
    /// Switch to an adjacent macOS space (Mission Control spaces, not virtual workspaces)
    Switch {
        /// Direction to switch (left, right, up, down)
        direction: String,
    },
}

#[derive(Subcommand)]
pub enum WorkspaceCommands {
    /// Switch to next workspace
    Next { skip_empty: Option<bool> },
    /// Switch to previous workspace
    Prev { skip_empty: Option<bool> },
    /// Switch to specific workspace
    Switch { workspace_id: usize },
    /// Move current window to workspace
    MoveWindow {
        workspace_id: usize,
        /// Switch to the destination workspace after moving the window.
        #[arg(long)]
        follow: bool,
        window_id: Option<u32>,
    },
    /// Create a new workspace
    Create,
    /// Destroy the active workspace, moving its windows to the neighbouring one
    Destroy,
    /// Switch to the last workspace
    Last,
    /// Cycle the active workspace through layout modes, e.g. `toggle-layout bsp stack`
    ToggleLayout {
        /// Two or more of: traditional, bsp, stack, master_stack, scrolling, floating
        #[arg(required = true, num_args = 1..)]
        modes: Vec<String>,
    },
    /// Set layout mode for a workspace (or active workspace when omitted)
    SetLayout {
        /// Workspace index (0-based). Defaults to active workspace if omitted.
        #[arg(long)]
        workspace_id: Option<usize>,
        /// Layout mode: traditional, bsp, stack, master_stack, scrolling, floating
        mode: String,
    },
}

#[derive(Subcommand)]
pub enum LayoutCommands {
    /// Move selection up the tree
    Ascend,
    /// Move selection down the tree
    Descend,
    /// Move the selected node in a direction
    MoveNode { direction: String },
    /// Join the selected window with neighbor in a direction
    JoinWindow { direction: String },
    /// Join with a neighbor, or unjoin when the selected window is already joined
    ConsumeOrExpelWindow { direction: String },
    /// Toggle stacked state for the selected container
    ToggleStack,
    /// Global orientation toggle that works consistently across layout modes (and between splits/stacks)
    ToggleOrientation,
    /// Unjoin previously joined windows
    Unjoin,
    /// Reset every split in the active workspace to an even share
    Balance,
    /// Focus the next window in the active workspace
    NextWindow,
    /// Focus the previous window in the active workspace
    PrevWindow,
    /// Rotate the whole tree a quarter turn (90, 180 or 270)
    Rotate { degrees: String },
    /// Mirror the whole tree across an axis (x or y)
    Mirror { axis: String },
    /// Toggle floating on the focused selection (tree focus)
    ToggleFocusFloat,
    /// Adjust master ratio by a delta (master/stack layout only)
    AdjustMasterRatio { delta: f64 },
    /// Adjust master count by a delta (master/stack layout only)
    AdjustMasterCount { delta: i32 },
    /// Promote the selected window into the master area (master/stack layout only)
    PromoteToMaster,
    /// Swap the first master with the first stack window (master/stack layout only)
    SwapMasterStack,
    /// Swap two windows by window id (`WindowId { pid: ..., idx: ... }`)
    SwapWindows { a: String, b: String },
    /// Scroll the strip by a normalized delta (scrolling layout only)
    ScrollStrip { delta: f64 },
    /// Snap the strip to the nearest column boundary (scrolling layout only)
    SnapStrip,
    /// Switch to the next preset column width (scrolling layout only).
    SwitchPresetColumnWidth {
        #[arg(long)]
        backwards: bool,
    },
    /// Toggle centering of the selected column in scrolling layout.
    /// If invoked again on the same selection, centering is removed.
    CenterSelection,
}

#[derive(Subcommand)]
pub enum ConfigCommands {
    /// Update animation settings
    SetAnimate {
        value: String,
    },
    SetAnimationDuration {
        value: f64,
    },
    SetAnimationFps {
        value: f64,
    },
    SetAnimationEasing {
        value: String,
    },

    /// Update mouse settings
    SetMouseFollowsFocus {
        #[arg(action = clap::ArgAction::Set)]
        value: bool,
    },
    SetMouseHidesOnFocus {
        #[arg(action = clap::ArgAction::Set)]
        value: bool,
    },
    SetFocusFollowsMouse {
        #[arg(action = clap::ArgAction::Set)]
        value: bool,
    },

    /// Update layout settings
    SetStackOffset {
        value: f64,
    },
    /// Set the default stack orientation behavior. Value should be one of:
    /// "perpendicular", "same", "horizontal", or "vertical"
    SetStackDefaultOrientation {
        value: String,
    },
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

    /// Update workspace settings
    SetWorkspaceNames {
        names: Vec<String>,
    },

    /// Generic set: set an arbitrary config key (dot-separated path) to a JSON value.
    /// Example: rift execute config set --key settings.animate --value true
    Set {
        /// Dot-separated key path (e.g. settings.animate or settings.layout.gaps.outer.top)
        key: String,
        /// Value should be valid JSON (true, 1, "string", {"a":1}), but if it's not valid JSON
        /// it will be treated as a string.
        value: String,
    },

    /// Get current config
    Get,

    /// Save current config to file
    Save,

    /// Reload config from file
    Reload,
}

#[derive(Subcommand)]
pub enum MissionControlCommands {
    /// Show all workspaces in mission control
    ShowAll,
    /// Show current workspace in mission control
    ShowCurrent,
    /// Dismiss mission control
    Dismiss,
}

#[derive(Subcommand)]
pub enum DisplayCommands {
    /// Focus a display by direction, index, or UUID.
    Focus {
        /// Direction relative to the current display (left, right, up, down).
        #[arg(long)]
        direction: Option<String>,
        /// Display index (0-based).
        #[arg(long)]
        index: Option<usize>,
        /// Display UUID.
        #[arg(long)]
        uuid: Option<String>,
    },
    /// Move mouse cursor to a display by index (0-based)
    MoveMouseToIndex {
        /// Display index (0-based)
        index: usize,
    },
    /// Move mouse cursor to a display by UUID
    MoveMouseToUuid {
        /// Display UUID
        uuid: String,
    },
    /// Move a window to a display by direction, index, or UUID.
    MoveWindow {
        /// Direction relative to the window's current display (left, right, up, down).
        #[arg(long)]
        direction: Option<String>,
        /// Display index (0-based).
        #[arg(long)]
        index: Option<usize>,
        /// Display UUID.
        #[arg(long)]
        uuid: Option<String>,
        /// Optional window id (window idx); defaults to the focused window if omitted.
        #[arg(long)]
        window_id: Option<u32>,
    },
}

#[derive(Subcommand)]
pub enum SubscribeCommands {
    /// Subscribe to Mach IPC events
    Mach {
        /// Event to subscribe to (workspace_changed, windows_changed, window_title_changed, focused_window_changed, stacks_changed, layout_changed, selection_changed, binding_mode_changed, config_changed, *)
        event: String,
    },
    /// Subscribe to events via CLI command execution
    Cli {
        /// Event to subscribe to (workspace_changed, windows_changed, window_title_changed, focused_window_changed, stacks_changed, layout_changed, selection_changed, binding_mode_changed, config_changed, *)
        #[arg(long)]
        event: String,
        /// Command to execute when event occurs
        #[arg(long)]
        command: String,
        /// Arguments to pass to command (event data will be appended as JSON)
        #[arg(long, allow_hyphen_values = true)]
        args: Vec<String>,
    },
    /// Unsubscribe from Mach IPC events
    UnsubMach {
        /// Event to unsubscribe from
        event: String,
    },
    /// Unsubscribe from CLI events
    UnsubCli {
        /// Event to unsubscribe from
        event: String,
    },
    /// List current CLI subscriptions
    ListCli,
}

/// Runs one client subcommand against the running rift, then exits.
///
/// Output and exit status are this function's own: success prints JSON on
/// stdout and exits 0, every failure explains itself on stderr and exits 1.
pub fn run(command: ClientCommand) -> ! {
    let request = match command {
        // Status probes the service and Dock as well as the running rift, so it
        // is not one IPC request and reports its own exit code.
        ClientCommand::Status { json } => {
            let report = crate::status::report();
            let printed = if json {
                write_json(&report, true)
            } else {
                print!("{}", report.render());
                Ok(())
            };
            if let Err(error) = printed {
                eprintln!("Failed to print the status report: {}", error);
                process::exit(1);
            }
            process::exit(if report.window_manager_is_up() { 0 } else { 1 });
        }
        ClientCommand::Subscribe {
            subscribe: SubscribeCommands::Mach { event },
        } => {
            if let Err(e) = run_mach_subscription(event) {
                eprintln!("Communication error: {}", e);
                eprintln!("Hint: ensure the rift service is running (try `rift service start`).");
                process::exit(1);
            }
            process::exit(0);
        }
        command => match build_request(command) {
            Ok(req) => req,
            Err(e) => {
                eprintln!("Error: {}", e);
                process::exit(1);
            }
        },
    };

    let client = match RiftMachClient::connect() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("Failed to connect to rift: {}", e);
            process::exit(1);
        }
    };

    // Send request and handle response.
    match client.send_request(&request) {
        Ok(resp) => match resp {
            RiftResponse::Success { data } => {
                if let Err(e) = write_json(
                    &data,
                    std::env::var("RIFT_CLI_PRETTY").map(|v| v != "0").unwrap_or(false),
                ) {
                    eprintln!("Failed to handle response: {}", e);
                    process::exit(1);
                }
            }
            RiftResponse::Error { error } => {
                match serde_json::to_string_pretty(&error) {
                    Ok(pretty) => eprintln!("{}", pretty),
                    Err(_) => eprintln!("Error: {}", error),
                }
                process::exit(1);
            }
            _ => {
                eprintln!("Received an unknown response shape from rift");
                process::exit(1);
            }
        },
        Err(e) => {
            eprintln!("Communication error: {}", e);
            eprintln!("Hint: ensure the rift service is running (try `rift service start`).");
            process::exit(1);
        }
    }

    process::exit(0)
}

fn build_request(command: ClientCommand) -> Result<RiftRequest, String> {
    match command {
        ClientCommand::Status { .. } => {
            unreachable!("status reports locally and never builds a request")
        }
        ClientCommand::Settings => Ok(RiftRequest::ExecuteCommand {
            command: rift_protocol::RiftCommand::Reactor(
                rift_protocol::ReactorCommand::OpenSettings,
            ),
        }),
        ClientCommand::Query { query } => build_query_request(query),
        ClientCommand::Execute { command } => build_execute_request(command),
        ClientCommand::Subscribe { subscribe } => build_subscribe_request(subscribe),
    }
}

fn build_query_request(query: QueryCommands) -> Result<RiftRequest, String> {
    match query {
        QueryCommands::Workspaces { space_id } => Ok(RiftRequest::GetWorkspaces { space_id }),
        QueryCommands::Windows { space_id } => Ok(RiftRequest::GetWindows { space_id }),
        QueryCommands::Displays => Ok(RiftRequest::GetDisplays),
        QueryCommands::Window { window_id } => {
            let window_id = protocol_window_id(&parse_window_id(&window_id)?)?;
            Ok(RiftRequest::GetWindowInfo { window_id })
        }
        QueryCommands::Applications => Ok(RiftRequest::GetApplications),
        QueryCommands::Layout { space_id, workspace_id } => {
            Ok(RiftRequest::GetLayoutState { space_id, workspace_id })
        }
        QueryCommands::WorkspaceLayout { space_id, workspace_id } => {
            Ok(RiftRequest::GetWorkspaceLayouts { space_id, workspace_id })
        }
        QueryCommands::BindingMode => Ok(RiftRequest::GetBindingMode),
        QueryCommands::Metrics => Ok(RiftRequest::GetMetrics),
    }
}

fn build_subscribe_request(sub: SubscribeCommands) -> Result<RiftRequest, String> {
    match sub {
        SubscribeCommands::Mach { event } => Ok(RiftRequest::Subscribe {
            event: parse_event_kind(&event)?,
        }),
        SubscribeCommands::Cli { event, command, args } => Ok(RiftRequest::SubscribeCli {
            event: parse_event_kind(&event)?,
            command,
            args,
        }),
        SubscribeCommands::UnsubMach { event } => Ok(RiftRequest::Unsubscribe {
            event: parse_event_kind(&event)?,
        }),
        SubscribeCommands::UnsubCli { event } => Ok(RiftRequest::UnsubscribeCli {
            event: parse_event_kind(&event)?,
        }),
        SubscribeCommands::ListCli => Ok(RiftRequest::ListCliSubscriptions),
    }
}

fn build_execute_request(execute: ExecuteCommands) -> Result<RiftRequest, String> {
    let rift_command = match execute {
        ExecuteCommands::BindingMode { mode } => CliCommand::Reactor(reactor::Command::Reactor(
            reactor::ReactorCommand::BindingMode(mode),
        )),
        ExecuteCommands::Window { window_cmd } => map_window_command(window_cmd)?,
        ExecuteCommands::Workspace { workspace_cmd } => map_workspace_command(workspace_cmd)?,
        ExecuteCommands::Layout { layout_cmd } => map_layout_command(layout_cmd)?,
        ExecuteCommands::Config { config_cmd } => map_config_command(config_cmd)?,
        ExecuteCommands::MissionControl { mission_cmd } => {
            map_mission_control_command(mission_cmd)?
        }
        ExecuteCommands::Display { display_cmd } => map_display_command(display_cmd)?,
        ExecuteCommands::Space { space_cmd } => map_space_command(space_cmd)?,
        ExecuteCommands::SaveAndExit => {
            CliCommand::Reactor(reactor::Command::Reactor(reactor::ReactorCommand::SaveAndExit))
        }
        ExecuteCommands::SaveLayout { file } => {
            let path = if file.master {
                crate::common::config::restore_file()
            } else {
                absolute_layout_path(file.path.expect("clap requires either PATH or --master"))?
            };
            CliCommand::Reactor(reactor::Command::Reactor(reactor::ReactorCommand::SaveLayout {
                path,
            }))
        }
        ExecuteCommands::LoadLayout { file, scope } => {
            let (path, source) = if file.master {
                (
                    crate::common::config::restore_file(),
                    layout::RestoreSource::CurrentSpace,
                )
            } else {
                (
                    absolute_layout_path(
                        file.path.expect("clap requires either PATH or --master"),
                    )?,
                    layout::RestoreSource::SavedActiveSpace,
                )
            };
            layout::LayoutEngine::validate_file(path.clone()).map_err(|error| {
                format!("could not load layout file at {}: {error}", path.display())
            })?;
            let scope = match scope {
                CliRestoreScope::Workspace => layout::RestoreScope::Workspace,
                CliRestoreScope::Space => layout::RestoreScope::Space,
                CliRestoreScope::Displays => layout::RestoreScope::Displays,
            };
            CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::RestoreLayout { path, scope, source },
            ))
        }
        ExecuteCommands::Debug => {
            CliCommand::Reactor(reactor::Command::Reactor(reactor::ReactorCommand::Debug))
        }
        ExecuteCommands::Trace { trace_cmd } => match trace_cmd {
            TraceCommands::Start { path } => {
                let path = Some(std::path::absolute(path).map_err(|e| e.to_string())?);
                CliCommand::Reactor(reactor::Command::Reactor(
                    reactor::ReactorCommand::RecordTrace { path },
                ))
            }
            TraceCommands::Stop => CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::RecordTrace { path: None },
            )),
            TraceCommands::Dump { path } => {
                let path = std::path::absolute(path).map_err(|e| e.to_string())?;
                CliCommand::Reactor(reactor::Command::Reactor(reactor::ReactorCommand::DumpTrace {
                    path,
                }))
            }
        },
        ExecuteCommands::Serialize => {
            CliCommand::Reactor(reactor::Command::Reactor(reactor::ReactorCommand::Serialize))
        }
        #[allow(deprecated)]
        ExecuteCommands::ToggleSpaceActivated => {
            eprintln!("this command is deprecated, use `rift execute space toggle-activated`");
            CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::ToggleSpaceActivated,
            ))
        }
        ExecuteCommands::ShowTiming => CliCommand::Reactor(reactor::Command::Metrics(
            crate::common::log::MetricsCommand::ShowTiming,
        )),
    };

    if let CliCommand::Config(crate::common::config::ConfigCommand::GetConfig) = &rift_command {
        return Ok(RiftRequest::GetConfig);
    }

    let command = into_protocol_command(rift_command)?;
    Ok(RiftRequest::ExecuteCommand { command })
}

fn into_protocol_command(command: CliCommand) -> Result<rift_protocol::RiftCommand, String> {
    match command {
        CliCommand::Config(command) => {
            Ok(rift_protocol::RiftCommand::Config(decode_protocol(command)?))
        }
        CliCommand::Reactor(reactor::Command::Layout(command)) => {
            Ok(rift_protocol::RiftCommand::Layout(decode_protocol(command)?))
        }
        CliCommand::Reactor(reactor::Command::Metrics(command)) => {
            Ok(rift_protocol::RiftCommand::Metrics(decode_protocol(command)?))
        }
        CliCommand::Reactor(reactor::Command::Reactor(command)) => {
            Ok(rift_protocol::RiftCommand::Reactor(decode_protocol(command)?))
        }
    }
}

fn decode_protocol<T, U>(value: T) -> Result<U, String>
where
    T: Serialize,
    U: DeserializeOwned, {
    serde_json::from_value(serde_json::to_value(value).map_err(|error| error.to_string())?)
        .map_err(|error| error.to_string())
}

fn absolute_layout_path(path: PathBuf) -> Result<PathBuf, String> {
    if path.is_absolute() {
        Ok(path)
    } else {
        std::env::current_dir()
            .map(|current_dir| current_dir.join(path))
            .map_err(|error| format!("could not resolve layout path: {error}"))
    }
}

fn map_window_command(cmd: WindowCommands) -> Result<CliCommand, String> {
    use layout::LayoutCommand as LC;
    match cmd {
        WindowCommands::Next => Ok(CliCommand::Reactor(reactor::Command::Layout(LC::NextWindow))),
        WindowCommands::Prev => Ok(CliCommand::Reactor(reactor::Command::Layout(LC::PrevWindow))),
        WindowCommands::Focus {
            direction,
            window_id,
            window_server_id,
        } => match (direction, window_id) {
            (Some(direction), None) => Ok(CliCommand::Reactor(reactor::Command::Layout(
                LC::MoveFocus(parse_focus_direction(&direction)?),
            ))),
            (None, Some(window_id)) => Ok(CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::FocusWindow {
                    window_id: parse_window_id(&window_id)?.into(),
                    window_server_id: window_server_id
                        .as_deref()
                        .map(parse_window_server_id)
                        .map(|result| result.map(|id| id.as_u32()))
                        .transpose()?,
                },
            ))),
            (None, None) => Err("window focus requires a direction or --window-id".to_string()),
            (Some(_), Some(_)) => {
                Err("window focus accepts either a direction or --window-id, not both".to_string())
            }
        },
        WindowCommands::ToggleFloat => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::ToggleWindowFloating,
        ))),
        WindowCommands::ToggleFullscreen => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::ToggleFullscreen,
        ))),
        WindowCommands::ToggleFullscreenWithinGaps => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::ToggleFullscreenWithinGaps),
        )),
        WindowCommands::ResizeGrow { orientation } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::ResizeWindowGrow(orientation.into())),
        )),
        WindowCommands::ResizeShrink { orientation } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::ResizeWindowShrink(orientation.into())),
        )),
        WindowCommands::ResizeBy { amount } => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::ResizeWindowBy { amount },
        ))),
        WindowCommands::Close { window_id } => {
            let window_server_id = window_id.as_deref().map(parse_window_server_id).transpose()?;
            Ok(CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::CloseWindow {
                    window_server_id: window_server_id.map(|id| id.as_u32()),
                },
            )))
        }
    }
}

fn parse_window_server_id(input: &str) -> Result<WindowServerId, String> {
    let trimmed = input.trim();
    if trimmed.is_empty() {
        return Err("window_server_id cannot be empty".to_string());
    }

    let value = if trimmed.starts_with("0x") {
        u32::from_str_radix(trimmed.trim_start_matches("0x"), 16)
            .map_err(|_| format!("Invalid hexadecimal window server id: {}", trimmed))?
    } else {
        trimmed.parse().map_err(|_| format!("Invalid window server id: {}", trimmed))?
    };
    Ok(WindowServerId::new(value))
}

fn parse_window_id(input: &str) -> Result<InternalWindowId, String> {
    let input = input.trim();
    if let Ok(window_id) = serde_json::from_str(input) {
        return Ok(window_id);
    }
    if let Some(window_id) = InternalWindowId::from_debug_string(input) {
        return Ok(window_id);
    }

    Err(format!(
        "Invalid window id '{}'; expected `{{\"pid\":123,\"idx\":456}}` or `WindowId {{ pid: 123, idx: 456 }}`",
        input
    ))
}

fn protocol_window_id(window_id: &InternalWindowId) -> Result<rift_protocol::WindowId, String> {
    rift_protocol::WindowId::new(window_id.pid, window_id.idx.get())
        .ok_or_else(|| "window id index must be non-zero".to_string())
}

fn parse_event_kind(input: &str) -> Result<EventKind, String> {
    match input.trim().to_ascii_lowercase().as_str() {
        "workspace_changed" => Ok(EventKind::WorkspaceChanged),
        "windows_changed" => Ok(EventKind::WindowsChanged),
        "window_title_changed" => Ok(EventKind::WindowTitleChanged),
        "focused_window_changed" => Ok(EventKind::FocusedWindowChanged),
        "stacks_changed" => Ok(EventKind::StacksChanged),
        "layout_changed" => Ok(EventKind::LayoutChanged),
        "selection_changed" => Ok(EventKind::SelectionChanged),
        "binding_mode_changed" => Ok(EventKind::BindingModeChanged),
        "config_changed" => Ok(EventKind::ConfigChanged),
        "*" => Ok(EventKind::All),
        other => Err(format!(
            "Invalid event '{}'; expected workspace_changed, windows_changed, window_title_changed, focused_window_changed, stacks_changed, layout_changed, selection_changed, binding_mode_changed, config_changed, or *",
            other
        )),
    }
}

fn parse_layout_mode(value: &str) -> Result<LayoutMode, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "traditional" => Ok(LayoutMode::Traditional),
        "bsp" => Ok(LayoutMode::Bsp),
        // Upstream's CLI has taken `floating` since its floating layout
        // (`1628c1c2`, v0.5.9). This tree was cut from it just before, and
        // the mode stayed out across two merges, leaving the floating layout
        // to the menu bar and to workspace rules.
        "floating" => Ok(LayoutMode::Floating),
        "stack" => Ok(LayoutMode::Stack),
        "master_stack" => Ok(LayoutMode::MasterStack),
        "scrolling" => Ok(LayoutMode::Scrolling),
        other => Err(format!(
            "Invalid layout mode '{}'; must be traditional, bsp, stack, master_stack, scrolling, or floating",
            other
        )),
    }
}

fn map_workspace_command(cmd: WorkspaceCommands) -> Result<CliCommand, String> {
    use layout::LayoutCommand as LC;
    match cmd {
        WorkspaceCommands::Next { skip_empty } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::NextWorkspace(skip_empty)),
        )),
        WorkspaceCommands::Prev { skip_empty } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::PrevWorkspace(skip_empty)),
        )),
        WorkspaceCommands::Switch { workspace_id } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::SwitchToWorkspace(workspace_id)),
        )),
        WorkspaceCommands::MoveWindow {
            workspace_id,
            follow,
            window_id,
        } => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::MoveWindowToWorkspace {
                workspace: WorkspaceSelector::Index(workspace_id),
                follow,
                window_id,
            },
        ))),
        WorkspaceCommands::Create => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::CreateWorkspace,
        ))),
        WorkspaceCommands::Destroy => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::DestroyWorkspace,
        ))),
        WorkspaceCommands::Last => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::SwitchToLastWorkspace,
        ))),
        WorkspaceCommands::ToggleLayout { modes } => {
            let modes = modes
                .iter()
                .map(|mode| parse_layout_mode(mode))
                .collect::<Result<Vec<_>, _>>()?;
            Ok(CliCommand::Reactor(reactor::Command::Layout(
                LC::ToggleWorkspaceLayout(modes),
            )))
        }
        WorkspaceCommands::SetLayout { workspace_id, mode } => {
            let mode = parse_layout_mode(&mode)?;
            Ok(CliCommand::Reactor(reactor::Command::Layout(
                LC::SetWorkspaceLayout { workspace: workspace_id, mode },
            )))
        }
    }
}

fn map_layout_command(cmd: LayoutCommands) -> Result<CliCommand, String> {
    use layout::LayoutCommand as LC;
    match cmd {
        LayoutCommands::Ascend => Ok(CliCommand::Reactor(reactor::Command::Layout(LC::Ascend))),
        LayoutCommands::Descend => Ok(CliCommand::Reactor(reactor::Command::Layout(LC::Descend))),
        LayoutCommands::MoveNode { direction } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::MoveNode(direction.into())),
        )),
        LayoutCommands::JoinWindow { direction } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::JoinWindow(direction.into())),
        )),
        LayoutCommands::ConsumeOrExpelWindow { direction } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::ConsumeOrExpelWindow(direction.into())),
        )),
        LayoutCommands::ToggleStack => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::ToggleStack)))
        }
        LayoutCommands::ToggleOrientation => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::ToggleOrientation,
        ))),
        LayoutCommands::Unjoin => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::UnjoinWindows)))
        }
        LayoutCommands::Balance => Ok(CliCommand::Reactor(reactor::Command::Layout(LC::Balance))),
        LayoutCommands::NextWindow => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::NextWindow)))
        }
        LayoutCommands::PrevWindow => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::PrevWindow)))
        }
        LayoutCommands::Rotate { degrees } => {
            let degrees = match degrees.as_str() {
                "90" => rift_protocol::RotateDegrees::Ninety,
                "180" => rift_protocol::RotateDegrees::OneEighty,
                "270" => rift_protocol::RotateDegrees::TwoSeventy,
                other => return Err(format!("invalid rotation {other}; expected 90, 180 or 270")),
            };
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::Rotate(
                degrees,
            ))))
        }
        LayoutCommands::Mirror { axis } => {
            let axis = match axis.to_ascii_lowercase().as_str() {
                "x" | "x-axis" => rift_protocol::MirrorAxis::X,
                "y" | "y-axis" => rift_protocol::MirrorAxis::Y,
                other => return Err(format!("invalid axis {other}; expected x or y")),
            };
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::Mirror(axis))))
        }
        LayoutCommands::ToggleFocusFloat => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::ToggleFocusFloating,
        ))),
        LayoutCommands::AdjustMasterRatio { delta } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::AdjustMasterRatio(delta)),
        )),
        LayoutCommands::AdjustMasterCount { delta } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::AdjustMasterCount { delta }),
        )),
        LayoutCommands::PromoteToMaster => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::PromoteToMaster,
        ))),
        LayoutCommands::SwapMasterStack => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::SwapMasterStack,
        ))),
        LayoutCommands::SwapWindows { a, b } => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::SwapWindows(parse_window_id(&a)?.into(), parse_window_id(&b)?.into()),
        ))),
        LayoutCommands::ScrollStrip { delta } => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::ScrollStrip {
                delta,
            })))
        }
        LayoutCommands::SnapStrip => {
            Ok(CliCommand::Reactor(reactor::Command::Layout(LC::SnapStrip)))
        }
        LayoutCommands::SwitchPresetColumnWidth { backwards } => Ok(CliCommand::Reactor(
            reactor::Command::Layout(LC::SwitchPresetColumnWidth { backwards }),
        )),
        LayoutCommands::CenterSelection => Ok(CliCommand::Reactor(reactor::Command::Layout(
            LC::CenterSelection,
        ))),
    }
}

fn map_config_command(cmd: ConfigCommands) -> Result<CliCommand, String> {
    use crate::common::config::{AnimationEasing, ConfigCommand};

    let cfg_cmd = match cmd {
        ConfigCommands::SetAnimate { value } => {
            let bool_value = match value.to_lowercase().as_str() {
                "true" | "on" => true,
                "false" | "off" => false,
                _ => return Err(format!("Invalid boolean value: {}. Use true/false", value)),
            };
            ConfigCommand::SetAnimate(bool_value)
        }
        ConfigCommands::SetAnimationDuration { value } => {
            ConfigCommand::SetAnimationDuration(value)
        }
        ConfigCommands::SetAnimationFps { value } => ConfigCommand::SetAnimationFps(value),
        ConfigCommands::SetAnimationEasing { value } => {
            let easing = match value.as_str() {
                "ease_in_out" => AnimationEasing::EaseInOut,
                "linear" => AnimationEasing::Linear,
                "ease_in_sine" => AnimationEasing::EaseInSine,
                "ease_out_sine" => AnimationEasing::EaseOutSine,
                "ease_in_out_sine" => AnimationEasing::EaseInOutSine,
                "ease_in_quad" => AnimationEasing::EaseInQuad,
                "ease_out_quad" => AnimationEasing::EaseOutQuad,
                "ease_in_out_quad" => AnimationEasing::EaseInOutQuad,
                "ease_in_cubic" => AnimationEasing::EaseInCubic,
                "ease_out_cubic" => AnimationEasing::EaseOutCubic,
                "ease_in_out_cubic" => AnimationEasing::EaseInOutCubic,
                "ease_in_quart" => AnimationEasing::EaseInQuart,
                "ease_out_quart" => AnimationEasing::EaseOutQuart,
                "ease_in_out_quart" => AnimationEasing::EaseInOutQuart,
                "ease_in_quint" => AnimationEasing::EaseInQuint,
                "ease_out_quint" => AnimationEasing::EaseOutQuint,
                "ease_in_out_quint" => AnimationEasing::EaseInOutQuint,
                "ease_in_expo" => AnimationEasing::EaseInExpo,
                "ease_out_expo" => AnimationEasing::EaseOutExpo,
                "ease_in_out_expo" => AnimationEasing::EaseInOutExpo,
                "ease_in_circ" => AnimationEasing::EaseInCirc,
                "ease_out_circ" => AnimationEasing::EaseOutCirc,
                "ease_in_out_circ" => AnimationEasing::EaseInOutCirc,
                _ => return Err(format!("Invalid animation easing: {}", value)),
            };
            ConfigCommand::SetAnimationEasing(easing)
        }
        ConfigCommands::SetMouseFollowsFocus { value } => {
            ConfigCommand::SetMouseFollowsFocus(value)
        }
        ConfigCommands::SetMouseHidesOnFocus { value } => {
            ConfigCommand::SetMouseHidesOnFocus(value)
        }
        ConfigCommands::SetFocusFollowsMouse { value } => {
            ConfigCommand::SetFocusFollowsMouse(value)
        }
        ConfigCommands::SetStackOffset { value } => ConfigCommand::SetStackOffset(value),
        ConfigCommands::SetStackDefaultOrientation { value } => {
            let parsed_value: serde_json::Value = serde_json::Value::String(value.clone());
            ConfigCommand::Set {
                key: "settings.layout.stack.default_orientation".to_string(),
                value: parsed_value,
            }
        }
        ConfigCommands::SetOuterGaps { top, left, bottom, right } => {
            ConfigCommand::SetOuterGaps { top, left, bottom, right }
        }
        ConfigCommands::SetInnerGaps { horizontal, vertical } => {
            ConfigCommand::SetInnerGaps { horizontal, vertical }
        }
        ConfigCommands::SetWorkspaceNames { names } => ConfigCommand::SetWorkspaceNames(names),
        ConfigCommands::Set { key, value } => {
            let parsed_value: Value = match serde_json::from_str(&value) {
                Ok(v) => v,
                Err(_) => Value::String(value.clone()),
            };
            ConfigCommand::Set { key, value: parsed_value }
        }
        ConfigCommands::Get => ConfigCommand::GetConfig,
        ConfigCommands::Save => ConfigCommand::SaveConfig,
        ConfigCommands::Reload => ConfigCommand::ReloadConfig,
    };

    Ok(CliCommand::Config(cfg_cmd))
}

fn map_mission_control_command(cmd: MissionControlCommands) -> Result<CliCommand, String> {
    match cmd {
        MissionControlCommands::ShowAll => Ok(CliCommand::Reactor(reactor::Command::Reactor(
            reactor::ReactorCommand::ShowMissionControlAll,
        ))),
        MissionControlCommands::ShowCurrent => Ok(CliCommand::Reactor(reactor::Command::Reactor(
            reactor::ReactorCommand::ShowMissionControlCurrent,
        ))),
        MissionControlCommands::Dismiss => Ok(CliCommand::Reactor(reactor::Command::Reactor(
            reactor::ReactorCommand::DismissMissionControl,
        ))),
    }
}

fn map_space_command(cmd: SpaceCommands) -> Result<CliCommand, String> {
    let command = match cmd {
        SpaceCommands::ToggleActivated => reactor::ReactorCommand::ToggleSpaceActivated,
        SpaceCommands::Switch { direction } => {
            reactor::ReactorCommand::SwitchSpace(parse_focus_direction(&direction)?)
        }
        SpaceCommands::SwitchTo { index } => {
            if index == 0 {
                return Err("space numbers are 1-based".to_string());
            }
            reactor::ReactorCommand::SwitchToSpace(index)
        }
        SpaceCommands::MoveWindow { index, follow } => {
            if index == 0 {
                return Err("space numbers are 1-based".to_string());
            }
            reactor::ReactorCommand::MoveWindowToSpace { index, follow }
        }
        SpaceCommands::Create => reactor::ReactorCommand::CreateSpace,
        SpaceCommands::Destroy => reactor::ReactorCommand::DestroySpace,
        SpaceCommands::RestoreDeparture => reactor::ReactorCommand::RestoreDepartureLayout,
    };

    Ok(CliCommand::Reactor(reactor::Command::Reactor(command)))
}

fn map_display_command(cmd: DisplayCommands) -> Result<CliCommand, String> {
    match cmd {
        DisplayCommands::Focus { direction, index, uuid } => {
            let selector = build_display_selector(direction, index, uuid)?;
            Ok(CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::FocusDisplay(selector),
            )))
        }
        DisplayCommands::MoveMouseToIndex { index } => {
            Ok(CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::MoveMouseToDisplay(DisplaySelector::Index(index)),
            )))
        }
        DisplayCommands::MoveMouseToUuid { uuid } => {
            Ok(CliCommand::Reactor(reactor::Command::Reactor(
                reactor::ReactorCommand::MoveMouseToDisplay(DisplaySelector::Uuid(uuid)),
            )))
        }
        DisplayCommands::MoveWindow {
            direction,
            index,
            uuid,
            window_id,
        } => Ok(CliCommand::Reactor(reactor::Command::Reactor(
            reactor::ReactorCommand::MoveWindowToDisplay {
                selector: build_display_selector(direction, index, uuid)?,
                window_id,
            },
        ))),
    }
}

fn build_display_selector(
    direction: Option<String>,
    index: Option<usize>,
    uuid: Option<String>,
) -> Result<DisplaySelector, String> {
    let provided =
        direction.is_some() as usize + index.is_some() as usize + uuid.is_some() as usize;
    if provided != 1 {
        return Err(
            "display selection requires exactly one of --direction, --index, or --uuid".to_string(),
        );
    }

    if let Some(direction) = direction {
        let parsed_direction = parse_focus_direction(&direction)?;
        Ok(DisplaySelector::Direction(parsed_direction))
    } else if let Some(index) = index {
        Ok(DisplaySelector::Index(index))
    } else if let Some(uuid) = uuid {
        Ok(DisplaySelector::Uuid(uuid))
    } else {
        unreachable!("At least one selector value is guaranteed to be provided")
    }
}

fn parse_focus_direction(value: &str) -> Result<layout::Direction, String> {
    match value.trim().to_ascii_lowercase().as_str() {
        "left" => Ok(layout::Direction::Left),
        "right" => Ok(layout::Direction::Right),
        "up" => Ok(layout::Direction::Up),
        "down" => Ok(layout::Direction::Down),
        other => Err(format!(
            "Invalid focus direction '{}'; must be left, right, up, or down",
            other
        )),
    }
}

fn write_json<T: Serialize>(value: &T, pretty: bool) -> Result<(), String> {
    let stdout = io::stdout();
    let mut handle = stdout.lock();
    let mut writer = io::BufWriter::new(&mut handle);

    if pretty {
        serde_json::to_writer_pretty(&mut writer, value).map_err(|e| e.to_string())?;
    } else {
        serde_json::to_writer(&mut writer, value).map_err(|e| e.to_string())?;
    }
    writer.write_all(b"\n").map_err(|e| e.to_string())?;
    writer.flush().map_err(|e| e.to_string())
}

fn run_mach_subscription(event: String) -> Result<(), String> {
    let pretty = std::env::var("RIFT_CLI_PRETTY").map(|v| v != "0").unwrap_or(false);
    let client = RiftMachClient::connect().map_err(|e| e.to_string())?;
    let event_kind = parse_event_kind(&event)?;
    let subscription = client.subscribe(event_kind).map_err(|e| e.to_string())?;

    loop {
        let event_payload = subscription.recv_event().map_err(|e| e.to_string())?;
        // Exit cleanly when output is closed by the consumer.
        if let Err(e) = write_json(&event_payload, pretty) {
            if e.contains("Broken pipe") {
                return Ok(());
            }
            return Err(format!("Failed to write event output: {e}"));
        }
    }
}

#[cfg(test)]
mod tests {
    use clap::{CommandFactory, Parser};

    use super::*;

    /// Both binaries flatten this same tree into their own top level.
    #[derive(Parser)]
    struct ClientTree {
        #[command(subcommand)]
        command: ClientCommand,
    }

    fn parse(args: &[&str]) -> Result<ClientCommand, clap::Error> {
        ClientTree::try_parse_from(std::iter::once("rift").chain(args.iter().copied()))
            .map(|tree| tree.command)
    }

    fn request(args: &[&str]) -> RiftRequest {
        let command = parse(args).unwrap_or_else(|error| panic!("{args:?}: {error}"));
        build_request(command).unwrap_or_else(|error| panic!("{args:?}: {error}"))
    }

    /// clap checks a tree's definitions only when it is built, and only in a
    /// debug build: a `bool` positional left as a `SetTrue` flag compiles,
    /// then panics on the first `-h` of its subcommand.
    #[test]
    fn the_client_tree_is_well_formed() { ClientTree::command().debug_assert(); }

    /// `floating` is a layout mode like the others to `set-layout` and
    /// `toggle-layout`, as it is to upstream's CLI. Without it the floating
    /// layout could be reached only from the menu bar or a workspace rule.
    #[test]
    fn set_layout_and_toggle_layout_take_floating() {
        let modes = |args: &[&str]| {
            let Ok(ClientCommand::Execute {
                command: ExecuteCommands::Workspace { workspace_cmd },
            }) = parse(args)
            else {
                panic!("{args:?}: not a workspace command");
            };
            match map_workspace_command(workspace_cmd) {
                Ok(CliCommand::Reactor(reactor::Command::Layout(
                    layout::LayoutCommand::SetWorkspaceLayout { mode, .. },
                ))) => vec![mode],
                Ok(CliCommand::Reactor(reactor::Command::Layout(
                    layout::LayoutCommand::ToggleWorkspaceLayout(modes),
                ))) => modes,
                Ok(_) => panic!("{args:?}: not a layout-mode command"),
                Err(error) => panic!("{args:?}: {error}"),
            }
        };
        assert_eq!(modes(&["execute", "workspace", "set-layout", "floating"]), [
            LayoutMode::Floating
        ]);
        assert_eq!(
            modes(&[
                "execute",
                "workspace",
                "set-layout",
                "--workspace-id",
                "2",
                "Floating"
            ]),
            [LayoutMode::Floating]
        );
        assert_eq!(
            modes(&["execute", "workspace", "toggle-layout", "bsp", "floating"]),
            [LayoutMode::Bsp, LayoutMode::Floating]
        );
        let refused = parse_layout_mode("tiling").unwrap_err();
        assert!(
            refused.contains("floating"),
            "the refusal lists every mode: {refused}"
        );
    }

    /// Every leaf that talks to rift builds a request, and the request is
    /// the same after the round trip through JSON that the wire gives it.
    /// The CLI names its commands with the reactor's own types and converts
    /// them by their JSON, so a variant the protocol lost, or one it spells
    /// differently, fails here rather than as a runtime error in front of
    /// the user. `load-layout` is left out (it reads the file first),
    /// `status` and `subscribe mach` because they never build one.
    #[test]
    fn every_client_command_builds_a_request_that_survives_the_wire() {
        let leaves = [
            "settings",
            "query workspaces",
            "query workspaces --space-id 3",
            "query windows",
            "query windows --space-id 3",
            "query displays",
            r#"query window {"pid":1,"idx":2}"#,
            "query applications",
            "query layout --space-id 3 --workspace-id 0",
            "query workspace-layout --space-id 3 --workspace-id 1",
            "query binding-mode",
            "query metrics",
            "execute binding-mode resize",
            "execute window next",
            "execute window prev",
            "execute window focus left",
            r#"execute window focus --window-id {"pid":1,"idx":2} --window-server-id 0x10"#,
            "execute window toggle-float",
            "execute window toggle-fullscreen",
            "execute window toggle-fullscreen-within-gaps",
            "execute window resize-grow --orientation vertical",
            "execute window resize-shrink --orientation smart",
            "execute window resize-by -- -0.1",
            "execute window close --window-id 42",
            "execute workspace next true",
            "execute workspace prev",
            "execute workspace switch 2",
            "execute workspace move-window 2 7 --follow",
            "execute workspace create",
            "execute workspace destroy",
            "execute workspace last",
            "execute workspace toggle-layout bsp stack",
            "execute workspace set-layout --workspace-id 1 scrolling",
            "execute workspace set-layout floating",
            "execute layout ascend",
            "execute layout descend",
            "execute layout move-node left",
            "execute layout join-window right",
            "execute layout consume-or-expel-window up",
            "execute layout toggle-stack",
            "execute layout toggle-orientation",
            "execute layout unjoin",
            "execute layout balance",
            "execute layout next-window",
            "execute layout prev-window",
            "execute layout rotate 270",
            "execute layout mirror y",
            "execute layout toggle-focus-float",
            "execute layout adjust-master-ratio 0.05",
            "execute layout adjust-master-count 1",
            "execute layout promote-to-master",
            "execute layout swap-master-stack",
            r#"execute layout swap-windows {"pid":1,"idx":1} {"pid":1,"idx":2}"#,
            "execute layout scroll-strip 0.1",
            "execute layout snap-strip",
            "execute layout switch-preset-column-width --backwards",
            "execute layout center-selection",
            "execute config set-animate on",
            "execute config set-animation-duration 0.2",
            "execute config set-animation-fps 60",
            "execute config set-animation-easing linear",
            "execute config set-mouse-follows-focus true",
            "execute config set-mouse-hides-on-focus false",
            "execute config set-focus-follows-mouse true",
            "execute config set-stack-offset 30",
            "execute config set-stack-default-orientation perpendicular",
            "execute config set-outer-gaps 1 2 3 4",
            "execute config set-inner-gaps 5 6",
            "execute config set-workspace-names one two",
            "execute config set settings.animate true",
            "execute config get",
            "execute config save",
            "execute config reload",
            "execute mission-control show-all",
            "execute mission-control show-current",
            "execute mission-control dismiss",
            "execute display focus --direction left",
            "execute display focus --uuid X",
            "execute display move-mouse-to-index 0",
            "execute display move-mouse-to-uuid X",
            "execute display move-window --index 1 --window-id 3",
            "execute space toggle-activated",
            "execute space switch-to 2",
            "execute space move-window 2 --follow",
            "execute space create",
            "execute space destroy",
            "execute space restore-departure",
            "execute space switch left",
            "execute save-and-exit",
            "execute save-layout /nonexistent/layout.ron",
            "execute save-layout --master",
            "execute debug",
            "execute trace start /nonexistent/rift.trace",
            "execute trace stop",
            "execute trace dump /nonexistent/rift.trace",
            "execute serialize",
            "execute toggle-space-activated",
            "execute show-timing",
            "subscribe cli --event * --command /usr/bin/true --args -x",
            "subscribe unsub-mach config_changed",
            "subscribe unsub-cli binding_mode_changed",
            "subscribe list-cli",
        ];
        for leaf in leaves {
            let request = request(&leaf.split_whitespace().collect::<Vec<_>>());
            let wire = serde_json::to_value(&request).unwrap();
            let back: RiftRequest = serde_json::from_value(wire.clone())
                .unwrap_or_else(|error| panic!("{leaf} sent {wire}: {error}"));
            assert_eq!(back, request, "{leaf}");
        }
        // The debug-text spelling of a window id has spaces in it.
        let request = request(&["query", "window", "WindowId { pid: 1, idx: 2 }"]);
        assert_eq!(request, RiftRequest::GetWindowInfo {
            window_id: rift_protocol::WindowId::new(1, 2).unwrap(),
        });
    }

    #[test]
    fn binding_mode_query_and_subscription_parse() {
        assert!(matches!(
            parse(&["query", "binding-mode"]).unwrap(),
            ClientCommand::Query {
                query: QueryCommands::BindingMode
            }
        ));
        assert_eq!(
            build_query_request(QueryCommands::BindingMode).unwrap(),
            RiftRequest::GetBindingMode
        );
        assert_eq!(
            parse_event_kind("binding_mode_changed").unwrap(),
            EventKind::BindingModeChanged
        );
        assert_eq!(
            parse_event_kind("config_changed").unwrap(),
            EventKind::ConfigChanged
        );
    }

    /// Upstream's client commands, which the fork's tree had not taken yet.
    #[test]
    fn upstream_client_commands_send_upstream_requests() {
        assert_eq!(
            serde_json::to_value(request(&["settings"])).unwrap(),
            serde_json::json!({
                "execute_command": { "command": { "reactor": "open_settings" } }
            })
        );
        assert_eq!(
            serde_json::to_value(request(&["execute", "binding-mode", "resize"])).unwrap(),
            serde_json::json!({
                "execute_command": { "command": { "reactor": { "binding_mode": "resize" } } }
            })
        );
        assert_eq!(
            serde_json::to_value(request(&[
                "execute",
                "layout",
                "switch-preset-column-width",
                "--backwards"
            ]))
            .unwrap(),
            serde_json::json!({
                "execute_command": {
                    "command": { "layout": { "switch_preset_column_width": { "backwards": true } } }
                }
            })
        );
        let ClientCommand::Execute {
            command: ExecuteCommands::LoadLayout { scope, .. },
        } = parse(&["execute", "load-layout", "--master", "--scope", "displays"]).unwrap()
        else {
            panic!("load-layout parses to load-layout");
        };
        assert!(matches!(scope, CliRestoreScope::Displays));
    }

    /// The three switches used to be `bool` positionals clap read as
    /// flags: no value was accepted, so they could only ever turn the
    /// setting off. Each takes its value now, and needs one.
    #[test]
    fn boolean_config_setters_take_their_value() {
        for (name, key) in [
            ("set-mouse-follows-focus", "set_mouse_follows_focus"),
            ("set-mouse-hides-on-focus", "set_mouse_hides_on_focus"),
            ("set-focus-follows-mouse", "set_focus_follows_mouse"),
        ] {
            for value in [true, false] {
                assert_eq!(
                    serde_json::to_value(request(&["execute", "config", name, &value.to_string()]))
                        .unwrap(),
                    serde_json::json!({
                        "execute_command": { "command": { "config": { key: value } } }
                    })
                );
            }
            assert!(
                parse(&["execute", "config", name]).is_err(),
                "{name} with no value"
            );
            assert!(
                parse(&["execute", "config", name, "maybe"]).is_err(),
                "{name} maybe"
            );
        }
    }

    #[test]
    fn execute_requests_use_typed_protocol_commands() {
        let request = build_execute_request(ExecuteCommands::Window {
            window_cmd: WindowCommands::Next,
        })
        .unwrap();

        assert_eq!(
            serde_json::to_value(request).unwrap(),
            serde_json::json!({
                "execute_command": { "command": { "layout": "next_window" } }
            })
        );
    }

    #[test]
    fn config_commands_are_not_embedded_as_json_strings() {
        let request = build_execute_request(ExecuteCommands::Config {
            config_cmd: ConfigCommands::SetAnimate { value: "true".into() },
        })
        .unwrap();

        assert_eq!(
            serde_json::to_value(request).unwrap(),
            serde_json::json!({
                "execute_command": { "command": { "config": { "set_animate": true } } }
            })
        );
    }
}
