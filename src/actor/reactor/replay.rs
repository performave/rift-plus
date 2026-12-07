//! Recording the reactor's input and replaying it offline.
//!
//! A trace holds the config, the layout, and then every event the reactor
//! handled together with every answer it got from the system while handling
//! them (see `sys::trace`). Replaying one through a fresh reactor reproduces
//! the recorded session exactly, with the frames rift would have written
//! captured instead of sent — and checked against the invariants a window
//! manager must keep no matter what the apps and the window server do.
//!
//! Record on the running instance with `rift execute trace start
//! <name>.trace` / `... trace stop`; drop the file into `tests/traces` and it
//! is replayed on every `cargo test`.
//!
//! Every trace in the corpus was recorded by this fork before it merged
//! upstream's reactor, whose events differ in places. `LegacyReader` maps the
//! fork's events onto the merged ones where an equivalent exists, and skips
//! (and counts) the few that have none, so an old trace always loads; what it
//! means after a skip is for the divergence point to say.

use std::cell::RefCell;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};

use objc2_core_foundation::{CGPoint, CGRect, CGSize};
use serde::{Deserialize, Serialize};
use serde_json::Value;
#[cfg(test)]
use tempfile::NamedTempFile;
use tracing::{Span, info};

use super::{Event, Reactor, ReactorCommand};
use crate::actor::app::{
    AppThreadHandle, FrameMode, Request, WindowId, WindowInfo, WindowInventoryToken, pid_t,
};
use crate::actor::spaces::ForwardedSpaceState;
use crate::actor::{self};
use crate::common::collections::{HashMap, HashSet};
use crate::common::config::Config;
use crate::layout_engine::LayoutEngine;
use crate::layout_engine::systems::LayoutSystem;
use crate::model::reactor::{Command, Requested};
use crate::model::tx_store::{TxSnapshot, TxSnapshotEntry, WindowTxStore};
use crate::model::window_store::{WindowRecord, WindowStore};
use crate::sys::event::MouseState;
use crate::sys::geometry::{CGRectExt, SameAs};
use crate::sys::screen::{ScreenInfo, SpaceId};
use crate::sys::trace::{self, SysLine};
use crate::sys::window_server::{self, WindowServerId, WindowServerInfo};

thread_local! {
    static DESERIALIZE_THREAD_HANDLE: RefCell<Option<AppThreadHandle>> = RefCell::new(None);
}

pub(super) fn deserialize_app_thread_handle() -> AppThreadHandle {
    DESERIALIZE_THREAD_HANDLE
        .with(|handle| handle.borrow().clone().expect("No deserialize thread handle set!"))
}

pub struct Record {
    file: Option<File>,
    #[cfg(test)]
    temp: Option<NamedTempFile>,
}

/// What a recording started mid-session carries besides the config and the
/// layout: the reactor's own state, which no event a replay is given would
/// rebuild.
pub(super) struct HeaderState<'a> {
    pub(super) windows: &'a WindowStore,
    pub(super) transactions: &'a WindowTxStore,
    pub(super) inventory: InventoryHeader,
}

/// The reactor's window-inventory bookkeeping, in a trace header.
///
/// An app answers an inventory request with the token it was asked with, and
/// the reactor takes only the answer to the request it has in flight for that
/// app. A replay starting from a fresh counter would ask with other tokens,
/// discard every answer the recording holds, and part from it at the first
/// window an inventory brings in. With the counter and the requests in flight
/// at the start, it asks exactly as live did.
#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub(super) struct InventoryHeader {
    next_request_id: u64,
    in_flight: Vec<(pid_t, WindowInventoryToken)>,
    pending: Vec<pid_t>,
}

impl InventoryHeader {
    fn of(manager: &super::managers::WindowInventoryManager) -> Self {
        let mut in_flight: Vec<_> =
            manager.in_flight.iter().map(|(pid, token)| (*pid, *token)).collect();
        in_flight.sort_by_key(|(pid, _)| *pid);
        let mut pending: Vec<_> = manager.pending.iter().copied().collect();
        pending.sort_unstable();
        Self {
            next_request_id: manager.next_request_id,
            in_flight,
            pending,
        }
    }

    fn apply(&self, manager: &mut super::managers::WindowInventoryManager) {
        manager.next_request_id = self.next_request_id;
        manager.in_flight = self.in_flight.iter().copied().collect();
        manager.pending = self.pending.iter().copied().collect();
    }
}

impl Record {
    pub fn new(path: Option<&Path>) -> Self {
        Self {
            file: path.map(|path| File::create(path).unwrap()),
            #[cfg(test)]
            temp: None,
        }
    }

    /// A recording into a file the caller has already created, so a path that
    /// cannot be written is an error for the caller to report rather than a
    /// panic in the reactor.
    fn writing_to(file: File) -> Self {
        Self {
            file: Some(file),
            #[cfg(test)]
            temp: None,
        }
    }

    #[cfg(test)]
    pub fn new_for_test(temp: NamedTempFile) -> Self { Self { file: None, temp: Some(temp) } }

    #[cfg(test)]
    #[allow(unused)]
    pub(super) fn temp(&mut self) -> Option<&mut NamedTempFile> { self.temp.as_mut() }

    fn file(&mut self) -> Option<&mut File> {
        #[cfg(test)]
        return self.file.as_mut().or(self.temp.as_mut().map(|temp| temp.as_file_mut()));
        #[cfg(not(test))]
        self.file.as_mut()
    }

    /// A recording from startup, `rift --record <path>`: the reactor's state
    /// is empty, and the header says so, so the replay issues the same
    /// transaction and inventory ids from the same start.
    pub(super) fn start(&mut self, config: &Config, layout: &LayoutEngine) {
        let windows = WindowStore::default();
        let transactions = WindowTxStore::new();
        self.start_with_state(
            config,
            layout,
            Some(HeaderState {
                windows: &windows,
                transactions: &transactions,
                inventory: InventoryHeader::default(),
            }),
        );
    }

    /// Starts a recording whose header also carries the reactor's window
    /// store, transaction store and inventory bookkeeping (`HeaderState`), so
    /// the replay starts from the state live was in rather than from what the
    /// synthetic launches can rebuild.
    pub(super) fn start_with_state(
        &mut self,
        config: &Config,
        layout: &LayoutEngine,
        state: Option<HeaderState<'_>>,
    ) {
        if self.file().is_none() {
            return;
        }
        // JSON, not RON: `LayoutSettings` is `#[serde(flatten)]`ed, which RON
        // cannot read back when it holds enum values.
        let config = serde_json::to_string(&config).unwrap();
        // The snapshot names each window by the fingerprint the window store
        // gives it. Written against an empty store, as it always was before
        // a recording could start mid-session, it reads back with every tiled
        // window dropped from its tree.
        let empty = WindowStore::default();
        let windows = state.as_ref().map_or(&empty, |state| state.windows);
        let layout = layout.serialize_to_string(windows);
        // A real recording goes through `sys::trace`, which interleaves the
        // system's answers with the events. The test temp file keeps the
        // old event-only shape.
        if let Some(file) = self.file.take() {
            trace::start_recording(file);
            trace::write_line(&config);
            trace::write_line(&layout);
            if let Some(state) = state {
                if let Ok(json) = serde_json::to_string(state.windows) {
                    trace::write_line(&format!("Windows {json}"));
                }
                if let Ok(json) = serde_json::to_string(&state.transactions.snapshot()) {
                    trace::write_line(&format!("Transactions {json}"));
                }
                if let Ok(json) = serde_json::to_string(&state.inventory) {
                    trace::write_line(&format!("Inventory {json}"));
                }
            }
            return;
        }
        let Some(file) = self.file() else { return };
        write!(file, "{config}\n{layout}\n").unwrap();
    }

    pub(super) fn on_event(&mut self, event: &Event) {
        if trace::is_recording() {
            if let Ok(json) = serde_json::to_string(&event) {
                trace::write_line(&format!("Ev {} {json}", trace::elapsed_ms()));
            }
            return;
        }
        let Ok(line) = ron::ser::to_string(&event) else {
            return;
        };
        let Some(file) = self.file() else { return };
        write!(file, "{line}\n").unwrap();
    }
}

impl Reactor {
    /// `trace start <path>` and `trace stop`.
    pub(super) fn record_trace(&mut self, path: Option<PathBuf>) -> anyhow::Result<()> {
        let Some(path) = path else {
            info!("Stopped recording the trace");
            self.recording_manager.record = Record::new(None);
            trace::stop_recording();
            return Ok(());
        };
        let file = File::create(&path).map_err(|error| {
            anyhow::anyhow!("could not record a trace to {}: {error}", path.display())
        })?;
        info!(?path, "Recording a trace");
        let mut record = Record::writing_to(file);
        record.start_with_state(
            &self.config,
            &self.layout_manager.layout_engine,
            Some(HeaderState {
                windows: &self.state.windows,
                transactions: &self.transaction_manager.store,
                inventory: InventoryHeader::of(&self.window_inventory_manager),
            }),
        );
        // A recording starts mid-session. Everything the reactor already
        // knows — the displays and spaces, the running apps and their windows —
        // goes in first, as the events a restart would deliver, so a replay
        // starts from the same state.
        record.on_event(&Event::SpaceStateChanged(self.space_state.clone()));
        let mut pids: Vec<pid_t> = self.app_manager.apps.keys().copied().collect();
        pids.sort_unstable();
        for pid in pids {
            let Some(app) = self.app_manager.apps.get(&pid) else {
                continue;
            };
            // The frame the window has, not the one it was first seen at
            // (`WindowInfo::frame`): a launch's frame is taken as the
            // window's current one.
            let visible_windows: Vec<(WindowId, WindowInfo)> = self
                .state
                .windows
                .iter_windows()
                .filter(|(wid, _)| wid.pid == pid)
                .map(|(wid, state)| {
                    (wid, WindowInfo {
                        frame: state.frame_monotonic,
                        ..state.info.clone()
                    })
                })
                .collect();
            let window_server_info: Vec<WindowServerInfo> = visible_windows
                .iter()
                .filter_map(|(_, info)| info.sys_id)
                .filter_map(|wsid| self.state.windows.get_window_server_info(wsid))
                .collect();
            record.on_event(&Event::ApplicationLaunched {
                pid,
                info: app.info.clone(),
                handle: app.handle.clone(),
                is_frontmost: self.main_window_tracker.is_globally_frontmost(pid),
                main_window: self.main_window_tracker.app_main_window(pid),
                visible_windows,
                window_server_info,
            });
        }
        // Focus: which app is in front, and which window has the window
        // server's focus. Neither is derivable from the launches.
        let frontmost = self
            .app_manager
            .apps
            .keys()
            .copied()
            .find(|pid| self.main_window_tracker.is_globally_frontmost(*pid));
        if let Some(pid) = frontmost {
            record.on_event(&Event::ApplicationGloballyActivated(pid));
        }
        if let Some(wid) = self.main_window_tracker.window_server_focus()
            && let Some(space) = self.best_space_for_window_id(wid)
        {
            record.on_event(&Event::WindowServerFocusChanged(wid, space));
        }
        self.recording_manager.record = record;
        // The replayed launches ask the window server about every window and
        // space; the live session did not, at this moment. Ask now so the
        // answers are on the record (see `sys::trace`).
        let wsids: Vec<WindowServerId> = self
            .state
            .windows
            .iter_windows()
            .filter_map(|(_, state)| state.info.sys_id)
            .collect();
        for wsid in wsids {
            let _ = window_server::get_window(wsid);
            let _ = window_server::get_window_with_transient(wsid);
            let _ = window_server::window_spaces(wsid);
            let _ = window_server::window_ordered_in(wsid);
            let _ = window_server::window_parent(wsid);
            let _ = window_server::window_is_sticky(wsid);
            let _ = window_server::window_tags(wsid);
            let _ = window_server::window_level(wsid.0);
            let _ = window_server::live_window_frame(wsid);
            let _ = window_server::app_window_suitability(wsid);
        }
        let mut spaces: Vec<SpaceId> = self.iter_active_spaces().collect();
        spaces.sort_unstable();
        for space in spaces {
            let _ = window_server::space_window_list_for_connection(&[space.get()], 0, false);
            let _ = window_server::key_focused_window(space);
            let _ = window_server::space_is_user(space.get());
            let _ = window_server::space_is_fullscreen(space.get());
        }
        let _ = window_server::active_space();
        let _ = window_server::current_cursor_location();
        let _ = crate::sys::event::get_mouse_state();
        Ok(())
    }
}

/// One line of a trace after its header lines.
#[derive(Debug)]
pub enum TraceLine {
    Event {
        ms: u64,
        event: Event,
    },
    Sys(SysLine),
    /// A frame written live.
    Out(trace::OutLine),
    /// An event the merged reactor has no equivalent for (`Recorded::Skipped`).
    /// It keeps its place, so every line after it has the number it always
    /// had.
    Skipped {
        ms: u64,
    },
}

/// A trace as `read_trace_with_handle` reads it.
struct ReadTrace {
    config: Config,
    layout: LayoutEngine,
    windows: Option<WindowStore>,
    transactions: Option<TxSnapshot>,
    inventory: Option<InventoryHeader>,
    lines: Vec<TraceLine>,
    /// Lines left out on purpose, by what they were and why. See
    /// `LegacyReader`.
    skipped: BTreeMap<String, usize>,
    /// What reading the config leniently changed (`read_config`).
    notes: Vec<String>,
}

/// The token a `WindowsDiscovered` gets when the trace predates tokens.
/// Live tokens start at request id 1, so this never collides with one.
const LEGACY_INVENTORY_TOKEN: WindowInventoryToken = WindowInventoryToken {
    request_id: 0,
    topology_revision: 0,
};

/// Traces recorded before an inventory carried a token (or a `successful`
/// flag) still replay: the missing fields are filled in here, and the
/// placeholder token is swapped for the one the replayed reactor has in
/// flight when the event is fed to it — see `fill_legacy_inventory_token`.
pub(super) fn legacy_windows_discovered(json: &str) -> Option<Event> {
    let mut value: serde_json::Value = serde_json::from_str(json).ok()?;
    let fields = value.get_mut("WindowsDiscovered")?.as_object_mut()?;
    if !fields.contains_key("token") {
        fields.insert(
            "token".to_string(),
            serde_json::to_value(LEGACY_INVENTORY_TOKEN).ok()?,
        );
    }
    fields.entry("successful").or_insert(serde_json::Value::Bool(true));
    serde_json::from_value(value).ok()
}

/// What one recorded event line is to the merged reactor.
pub(super) enum Recorded {
    Event(Event),
    /// A fork event with no equivalent here, named for the report.
    Skipped(&'static str),
}

/// Reads the events a trace holds, mapping the ones this fork recorded
/// before the merge onto upstream's:
///
/// - the unit `MouseUp` is `MouseUp(Left)`;
/// - `MouseDragged`, a pointer sample of a plain drag, is `DragMotion`;
/// - a modifier move or resize (`MouseModifierDragBegin`) is
///   `ModifierMouseDown`, a plain drag that grabbed a tile's edge
///   (`MouseEdgeDragBegin`) is `EdgeMouseDown`, and the
///   `MouseModifierDrag`s that follow either, measured from where it began,
///   are `DragMotion`s at the pointer. All are the left button's: the fork's
///   `MouseUp` named none, and reads as the left one;
/// - `WindowServerVisibilityChanged` is `WindowServerHidden` or `Unhidden`;
/// - a fork `SpaceStateChanged` becomes upstream's snapshot, numbered the
///   way upstream's spaces actor numbers its revisions;
/// - a `WindowsDiscovered` from before tokens gets the placeholder token.
///
/// And it corrects the fork's synthetic launches, whose windows carry the
/// frame the window had when rift first saw it (`WindowInfo::frame`) rather
/// than the one it has (`frame_monotonic`): the fork replayed them over its
/// own window-store header, which put the frames right, and the merged
/// reactor takes a launch's frame as the window's.
#[derive(Default)]
pub(super) struct LegacyReader {
    /// The modifier drag under way: where it began, and whether it moves the
    /// window rather than resizing it.
    modifier_drag: Option<(CGPoint, bool)>,
    /// The last snapshot made from a fork one, to number the next.
    space_state: Option<ForwardedSpaceState>,
    /// The frames the fork's store header had, for each window's first
    /// launch; taken as they are used.
    launch_frames: HashMap<WindowId, CGRect>,
}

/// The fork's `ForwardedSpaceState`, as its traces carry it: the fields
/// upstream's snapshot has, and none of the fork's own (the churn and
/// quarantine flags, which upstream's spaces actor settles before a snapshot
/// is ever sent).
#[derive(Deserialize, Default)]
#[serde(default)]
struct ForkSpaceState {
    screens: Vec<ScreenInfo>,
    fullscreen_spaces: HashSet<SpaceId>,
    has_seen_display_set: bool,
    active_spaces: HashSet<SpaceId>,
    menu_bar_space: Option<SpaceId>,
    command_space: Option<SpaceId>,
    display_space_ids: HashMap<String, Vec<SpaceId>>,
    space_remaps: Vec<(SpaceId, SpaceId)>,
    display_set_changed: bool,
    should_force_refresh_layout: bool,
    resized_spaces: Vec<(SpaceId, f64, f64)>,
    active_window_spaces: HashMap<WindowServerId, SpaceId>,
    releases_lifecycle_refresh_quarantine: bool,
}

impl LegacyReader {
    pub(super) fn read(&mut self, json: &str) -> Result<Recorded, String> {
        let value: Value = match serde_json::from_str(json) {
            Ok(value) => value,
            // Not JSON: the oldest traces wrote their events as RON.
            Err(json_error) => {
                return ron::de::from_str(json)
                    .map(Recorded::Event)
                    .map_err(|_| format!("{json_error}: {}", head(json)));
            }
        };
        if value.as_str() == Some("MouseUp") {
            self.modifier_drag = None;
            return Ok(Recorded::Event(Event::MouseUp(
                crate::actor::drag::MouseButton::Left,
            )));
        }
        let Some((variant, fields)) = value
            .as_object()
            .and_then(|object| (object.len() == 1).then(|| object.iter().next()).flatten())
        else {
            return self.upstream(value, json);
        };
        let number = |key: &str| fields.get(key).and_then(Value::as_f64).unwrap_or(0.0);
        match variant.as_str() {
            "MouseDragged" => Ok(Recorded::Event(Event::DragMotion(
                crate::actor::drag::DragMotion {
                    point: CGPoint::new(number("x"), number("y")),
                },
            ))),
            "MouseModifierDragBegin" => {
                let at = fields.get("at").map_or(CGPoint::ZERO, |at| {
                    CGPoint::new(
                        at.get("x").and_then(Value::as_f64).unwrap_or(0.0),
                        at.get("y").and_then(Value::as_f64).unwrap_or(0.0),
                    )
                });
                let moves = fields.get("action").and_then(Value::as_str) == Some("move");
                self.modifier_drag = Some((at, moves));
                Ok(Recorded::Event(Event::ModifierMouseDown {
                    button: crate::actor::drag::MouseButton::Left,
                    point: at,
                    action: if moves {
                        crate::common::config::MouseDragAction::Move
                    } else {
                        crate::common::config::MouseDragAction::Resize
                    },
                    window: fields
                        .get("window")
                        .and_then(Value::as_u64)
                        .map(|id| WindowServerId::new(id as u32)),
                }))
            }
            "MouseModifierDrag" => match self.modifier_drag {
                Some((at, _)) => Ok(Recorded::Event(Event::DragMotion(
                    crate::actor::drag::DragMotion {
                        point: CGPoint::new(at.x + number("dx"), at.y + number("dy")),
                    },
                ))),
                None => Ok(Recorded::Skipped("MouseModifierDrag (no drag began)")),
            },
            "MouseEdgeDragBegin" => {
                let at = fields.get("at").map_or(CGPoint::ZERO, |at| {
                    CGPoint::new(
                        at.get("x").and_then(Value::as_f64).unwrap_or(0.0),
                        at.get("y").and_then(Value::as_f64).unwrap_or(0.0),
                    )
                });
                let Some(window) = fields.get("window").and_then(Value::as_u64) else {
                    return Err(format!("an edge drag without a window: {}", head(json)));
                };
                self.modifier_drag = Some((at, false));
                Ok(Recorded::Event(Event::EdgeMouseDown {
                    window: WindowServerId::new(window as u32),
                    point: at,
                    horizontal: fields.get("horizontal").and_then(Value::as_bool),
                    vertical: fields.get("vertical").and_then(Value::as_bool),
                }))
            }
            "WindowServerVisibilityChanged" => {
                let (Some(wsid), Some(visible)) = (
                    fields.get(0).and_then(Value::as_u64),
                    fields.get(1).and_then(Value::as_bool),
                ) else {
                    return Err(format!("a visibility change without a window: {}", head(json)));
                };
                let wsid = WindowServerId::new(wsid as u32);
                Ok(Recorded::Event(if visible {
                    Event::WindowServerUnhidden(wsid)
                } else {
                    Event::WindowServerHidden(wsid)
                }))
            }
            "SpaceStateChanged" if fields.get("revision").is_none() => {
                let fork: ForkSpaceState =
                    serde_json::from_value(fields.clone()).map_err(|error| {
                        format!("a fork space snapshot that does not read: {error}")
                    })?;
                Ok(Recorded::Event(Event::SpaceStateChanged(self.number(fork))))
            }
            _ => self.upstream(value, json),
        }
    }

    /// An event in upstream's shape, or a `WindowsDiscovered` from before
    /// tokens.
    fn upstream(&mut self, value: Value, json: &str) -> Result<Recorded, String> {
        match serde_json::from_value::<Event>(value) {
            Ok(mut event) => {
                if let Event::SpaceStateChanged(snapshot) = &event {
                    self.space_state = Some(snapshot.clone());
                }
                if let Event::ApplicationLaunched { visible_windows, .. } = &mut event {
                    for (wid, info) in visible_windows {
                        if let Some(frame) = self.launch_frames.remove(wid) {
                            info.frame = frame;
                        }
                    }
                }
                Ok(Recorded::Event(event))
            }
            Err(error) => legacy_windows_discovered(json)
                .map(Recorded::Event)
                .ok_or_else(|| format!("{error}: {}", head(json))),
        }
    }

    /// Upstream's spaces actor sends each snapshot with a revision, bumped
    /// whenever the snapshot changes what is presented or which desktop each
    /// window is on, and kept when it only restates the last one; a window
    /// inventory is accepted only for the revision it was asked under. The
    /// fork's snapshots carry no revision, so they are numbered by that rule.
    fn number(&mut self, fork: ForkSpaceState) -> ForwardedSpaceState {
        let mut snapshot = ForwardedSpaceState {
            revision: 0,
            // The fork sent its snapshot before the first display set only
            // at startup, empty; upstream would not have sent it at all.
            authoritative: fork.has_seen_display_set,
            membership_complete: true,
            screens: fork.screens,
            fullscreen_spaces: fork.fullscreen_spaces,
            // The fork learnt of destroyed desktops through events the
            // recorder skipped; its traces never say.
            destroyed_spaces: HashSet::default(),
            active_spaces: fork.active_spaces,
            menu_bar_space: fork.menu_bar_space,
            command_space: fork.command_space,
            // The fork's snapshots listed each display's desktops in Mission
            // Control order.
            display_space_order: fork.display_space_ids.clone(),
            display_space_ids: fork.display_space_ids,
            space_remaps: fork.space_remaps,
            display_set_changed: fork.display_set_changed,
            should_force_refresh_layout: fork.should_force_refresh_layout,
            resized_spaces: fork
                .resized_spaces
                .into_iter()
                .map(|(space, width, height)| (space, CGSize::new(width, height)))
                .collect(),
            active_window_spaces: fork.active_window_spaces,
            releases_lifecycle_refresh_quarantine: fork.releases_lifecycle_refresh_quarantine,
            // The fork never read desktop names.
            space_names: HashMap::default(),
        };
        snapshot.revision = match &self.space_state {
            None => 1,
            Some(previous)
                if snapshot.presentation_changed(previous)
                    || previous.active_window_spaces != snapshot.active_window_spaces
                    || previous.membership_complete != snapshot.membership_complete =>
            {
                previous.revision + 1
            }
            Some(previous) => previous.revision,
        };
        self.space_state = Some(snapshot.clone());
        snapshot
    }
}

fn head(text: &str) -> &str { &text[..text.floor_char_boundary(160)] }

/// The config header. A config this build does not read as it is — every
/// trace recorded before the merge, whose settings the merged config renamed,
/// dropped or added to — is read leniently, and each change is a note for the
/// report:
///
/// - keys this build does not know are dropped, and keys it has and the
///   recording lacks get this build's defaults;
/// - failing that, recorded values go back to this build's defaults one at a
///   time, each replacement kept only if it moves the parse error further
///   into the text (a key binding to a command that no longer exists: hotkeys
///   are not replayed, the trace carries the commands).
///
/// A setting the merged build dropped runs at the merged default; if that
/// changes behaviour, the write comparison says so.
pub(super) fn read_config(line: &str, notes: &mut Vec<String>) -> Result<Config, String> {
    let strict = match serde_json::from_str::<Config>(line) {
        Ok(config) => return Ok(config),
        Err(error) => error.to_string(),
    };
    if let Ok(config) = ron::de::from_str::<Config>(line) {
        return Ok(config);
    }
    let recorded: Value = serde_json::from_str(line)
        .map_err(|error| format!("{strict}; and it is not JSON: {error}"))?;
    let defaults = serde_json::to_value(Config::default()).map_err(|error| error.to_string())?;
    let mut changes = Vec::new();
    let mut merged = merge(&defaults, &recorded, "", &mut changes);
    let mut error = match parse_config(&merged) {
        Ok(config) => return finish_config(config, &strict, changes, notes),
        Err(error) => error,
    };
    // Recorded values back to this build's default, one at a time: a value
    // whose type changed (a key binding to a command this build no longer
    // has) is not something a merge of keys can mend. Fields are read in the
    // order they are written, so a replacement that moves the error further
    // into the text has mended the value it was stuck on.
    let mut leaves = Vec::new();
    differing_leaves(&defaults, &merged, "", &mut leaves);
    for _ in 0..16 {
        let mut progress = None;
        for path in &leaves {
            let mut candidate = merged.clone();
            set_path(&mut candidate, path, lookup(&defaults, path).cloned());
            match parse_config(&candidate) {
                Ok(config) => {
                    changes.push(format!("{path} does not read here; replaced by the default"));
                    return finish_config(config, &strict, changes, notes);
                }
                Err(next) if next.0 > error.0 => {
                    progress = Some((path.clone(), candidate, next));
                    break;
                }
                Err(_) => {}
            }
        }
        let Some((path, candidate, next)) = progress else {
            break;
        };
        changes.push(format!("{path} does not read here; replaced by the default"));
        merged = candidate;
        error = next;
    }
    Err(format!("{strict}; even leniently: {}", error.1))
}

/// A config from its JSON value, or where in the text and why it fails.
fn parse_config(value: &Value) -> Result<Config, (usize, String)> {
    let text = value.to_string();
    let parsed = serde_json::from_str::<Config>(&text);
    parsed.map_err(|error| (error.column(), error.to_string()))
}

fn finish_config(
    config: Config,
    strict: &str,
    changes: Vec<String>,
    notes: &mut Vec<String>,
) -> Result<Config, String> {
    notes.push(format!("config does not read strictly: {strict}"));
    notes.extend(changes.into_iter().map(|change| format!("config: {change}")));
    Ok(config)
}

fn join(path: &str, key: &str) -> String {
    if path.is_empty() {
        key.to_string()
    } else {
        format!("{path}.{key}")
    }
}

/// `recorded` laid over `defaults`: the recording's value wherever this build
/// has the key, this build's default wherever it does not, and nothing this
/// build does not know. An object is merged key by key only when it reads as
/// the same struct on both sides (some key in common); an empty default is a
/// free-form map and an object sharing no key is another enum variant, and
/// both are taken as recorded.
fn merge(defaults: &Value, recorded: &Value, path: &str, changes: &mut Vec<String>) -> Value {
    let (Value::Object(defaults), Value::Object(recorded)) = (defaults, recorded) else {
        return recorded.clone();
    };
    if defaults.is_empty() || !defaults.keys().any(|key| recorded.contains_key(key)) {
        return Value::Object(recorded.clone());
    }
    let mut merged = serde_json::Map::new();
    for (key, default) in defaults {
        let at = join(path, key);
        let value = match recorded.get(key) {
            Some(value) => merge(default, value, &at, changes),
            None => {
                changes.push(format!("{at} missing; this build's default {default}"));
                default.clone()
            }
        };
        merged.insert(key.clone(), value);
    }
    for (key, value) in recorded {
        if !defaults.contains_key(key) {
            let at = join(path, key);
            changes.push(format!("{at} unknown here; dropped (recorded {value})"));
        }
    }
    Value::Object(merged)
}

/// Every path at which `value` differs from `defaults`, objects descended
/// into, anything else a leaf.
fn differing_leaves(defaults: &Value, value: &Value, path: &str, out: &mut Vec<String>) {
    if let (Value::Object(defaults), Value::Object(value)) = (defaults, value) {
        for (key, item) in value {
            let at = join(path, key);
            match defaults.get(key) {
                Some(default) => differing_leaves(default, item, &at, out),
                None => out.push(at),
            }
        }
    } else if defaults != value {
        out.push(path.to_string());
    }
}

fn lookup<'a>(value: &'a Value, path: &str) -> Option<&'a Value> {
    path.split('.').try_fold(value, |value, key| value.get(key))
}

fn lookup_mut<'a>(value: &'a mut Value, path: &str) -> Option<&'a mut Value> {
    path.split('.').try_fold(value, |value, key| value.get_mut(key))
}

fn set_path(value: &mut Value, path: &str, replacement: Option<Value>) {
    let (parent, key) = match path.rsplit_once('.') {
        Some((parent, key)) => (lookup_mut(value, parent), key),
        None => (Some(value), path),
    };
    let Some(Value::Object(parent)) = parent else {
        return;
    };
    match replacement {
        Some(replacement) => parent.insert(key.to_string(), replacement),
        None => parent.remove(key),
    };
}

/// The `Windows` header as this build reads it.
pub(super) enum WindowsHeader {
    /// Written by this build.
    Merged(WindowStore),
    /// The fork's store, put into the merged one's shape (`fork_window_store`).
    /// `frames` is each window's frame as the fork had it: the frame the
    /// trace's synthetic launches should have carried, and did not.
    Fork {
        store: WindowStore,
        frames: HashMap<WindowId, CGRect>,
    },
    /// The fork's store in a shape the conversion does not know: the replay
    /// rebuilds the store from the synthetic launches, as it did for the
    /// traces from before the header existed.
    Unread,
}

pub(super) fn read_windows_header(json: &str) -> Result<WindowsHeader, String> {
    let error = match serde_json::from_str::<WindowStore>(json) {
        Ok(store) => return Ok(WindowsHeader::Merged(store)),
        Err(error) => error,
    };
    match serde_json::from_str::<Value>(json) {
        Ok(Value::Object(fork)) if fork.contains_key("windows") => Ok(fork_window_store(&fork)
            .map_or(WindowsHeader::Unread, |(store, frames)| WindowsHeader::Fork {
                store,
                frames,
            })),
        _ => Err(error.to_string()),
    }
}

/// The fork's `WindowStore`, as the merged store. The fork's was an earlier
/// form of upstream's own, so the records carry over field for field: the
/// workspace a window belongs to was the pair of desktop and workspace and is
/// the workspace alone, and the fork's per-window placement and pending
/// operation have no counterpart (the engine owns placement, and a pending
/// transfer is the merged reactor's to start).
///
/// Every field the merged store has and the fork's never did starts at the
/// merged default. Named one by one, the conversion broke silently the day a
/// port added one (port 6's ghost hold and reassert set): every fork header
/// was then dropped, the store rebuilt from launches that carry each
/// window's first-seen frame, and the prelude's arrange, which only puts
/// windows where they already were, read as moving them.
fn fork_window_store(
    fork: &serde_json::Map<String, Value>,
) -> Option<(WindowStore, HashMap<WindowId, CGRect>)> {
    use serde_json::json;
    let workspace = |value: Option<&Value>| {
        value
            .and_then(|value| value.get("workspace_id"))
            .cloned()
            .unwrap_or(Value::Null)
    };
    let pairs = |key: &str| fork.get(key).and_then(Value::as_array).cloned().unwrap_or_default();
    let record_defaults = serde_json::to_value(WindowRecord::default()).ok()?;
    let mut frames = HashMap::default();
    let mut windows = Vec::new();
    for pair in pairs("windows") {
        let [wid, record] = pair.as_array()?.as_slice() else {
            return None;
        };
        let state = record.get("state").cloned().unwrap_or(Value::Null);
        if let Some(frame) = state.get("frame_monotonic") {
            let wid: WindowId = serde_json::from_value(wid.clone()).ok()?;
            let frame = crate::sys::geometry::CGRectDef::deserialize(frame).ok()?;
            frames.insert(wid, frame);
        }
        windows.push(json!([wid, over_defaults(&record_defaults, json!({
            "state": state,
            "window_server_id": record.get("window_server_id").cloned().unwrap_or(Value::Null),
            "workspace": workspace(record.get("workspace")),
            "visibility": record.get("visibility").cloned().unwrap_or(json!("Unknown")),
            "ax_invalidated": false,
            "pending_transfer": null,
            "rule_floating": record.get("rule_floating").cloned().unwrap_or(json!(false)),
            "user_floating": record.get("user_floating").cloned().unwrap_or(Value::Null),
            "floating_display_geometry": null,
            "claim": null,
        }))]));
    }
    let mut workspace_windows: Vec<(Value, Vec<Value>)> = Vec::new();
    for pair in pairs("workspace_windows") {
        let [key, members] = pair.as_array()?.as_slice() else {
            return None;
        };
        let id = workspace(Some(key));
        let members = members.as_array()?.clone();
        match workspace_windows.iter_mut().find(|(existing, _)| *existing == id) {
            Some((_, existing)) => existing.extend(members),
            None => workspace_windows.push((id, members)),
        }
    }
    let fullscreen: Vec<Value> = pairs("native_fullscreen_records_by_original_window")
        .into_iter()
        .map(|pair| {
            let [wid, record] = pair.as_array()?.as_slice() else {
                return None;
            };
            let mut record = record.as_object()?.clone();
            let id = workspace(record.get("workspace"));
            record.insert("workspace".to_string(), id);
            Some(json!([wid, record]))
        })
        .collect::<Option<_>>()?;
    let store_defaults = serde_json::to_value(WindowStore::default()).ok()?;
    let merged = over_defaults(
        &store_defaults,
        json!({
            "topology_revision": 0,
            "operation_generation": 0,
            "windows": windows,
            "app_windows": pairs("app_windows"),
            "window_servers": pairs("window_servers"),
            "workspace_windows": workspace_windows
                .into_iter()
                .map(|(id, members)| json!([id, members]))
                .collect::<Vec<_>>(),
            "native_fullscreen_records_by_original_window": fullscreen,
            "native_fullscreen_original_window_by_current_window":
                pairs("native_fullscreen_original_window_by_current_window"),
            "native_fullscreen_original_window_by_window_server":
                pairs("native_fullscreen_original_window_by_window_server"),
            "claims": [],
        }),
    );
    Some((serde_json::from_value(merged).ok()?, frames))
}

/// `fields` over `defaults`, key by key: an object with every key of both,
/// `fields` winning.
fn over_defaults(defaults: &Value, fields: Value) -> Value {
    match (defaults, fields) {
        (Value::Object(defaults), Value::Object(fields)) => {
            let mut merged = defaults.clone();
            merged.extend(fields);
            Value::Object(merged)
        }
        (_, fields) => fields,
    }
}

/// A fork snapshot's floating positions, made the frames the floats were at.
///
/// The merged layout puts a floating window at its stored position on every
/// arrange, and a snapshot read back is a restore: each window is adopted at
/// its saved frame. The fork kept a float where the app said it was and let
/// its stored position go stale, so its snapshot would send every float that
/// had moved back to where it once was, the moment the replay first arranges.
/// A float that is not parked takes the frame the fork's store had for it; a
/// parked one keeps its stored position, where it returns when shown.
fn refresh_fork_float_positions(
    layout: &str,
    frames: &HashMap<WindowId, CGRect>,
    screens: &[CGRect],
) -> String {
    let schema = regex::Regex::new(r#""schema_version":(\d+)"#).unwrap();
    let fork = schema
        .captures(layout)
        .and_then(|caps| caps[1].parse::<u32>().ok())
        .is_none_or(|version| version <= 3);
    if !fork || frames.is_empty() {
        return layout.to_string();
    }
    let n = r"(-?[0-9][0-9.eE+-]*)";
    let entry = regex::Regex::new(&format!(
        r"\(pid:(-?\d+),idx:(\d+)\)\):\(origin:\(x:{n},y:{n}\),size:\(width:{n},height:{n}\)\)"
    ))
    .unwrap();
    let parked = |frame: CGRect| {
        screens
            .iter()
            .all(|screen| crate::model::HiddenWindowPlacement::is_hidden(*screen, frame, screens))
    };
    entry
        .replace_all(layout, |caps: &regex::Captures| {
            let window = caps[1].parse::<pid_t>().ok().zip(caps[2].parse::<u32>().ok()).and_then(
                |(pid, idx)| {
                    Some(WindowId {
                        pid,
                        idx: std::num::NonZeroU32::new(idx)?,
                    })
                },
            );
            match window.and_then(|window| frames.get(&window)).filter(|frame| !parked(**frame)) {
                Some(frame) => format!(
                    "(pid:{},idx:{})):(origin:(x:{:?},y:{:?}),size:(width:{:?},height:{:?}))",
                    &caps[1],
                    &caps[2],
                    frame.origin.x,
                    frame.origin.y,
                    frame.size.width,
                    frame.size.height
                ),
                None => caps[0].to_string(),
            }
        })
        .into_owned()
}

/// The `Transactions` header: the merged form, or the fork's bare list.
pub(super) fn read_transactions_header(json: &str) -> Result<TxSnapshot, String> {
    if let Ok(snapshot) = serde_json::from_str::<TxSnapshot>(json) {
        return Ok(snapshot);
    }
    let entries =
        serde_json::from_str::<Vec<TxSnapshotEntry>>(json).map_err(|error| error.to_string())?;
    Ok(TxSnapshot { sequence: None, entries })
}

fn read_trace_with_handle(path: &Path, handle: AppThreadHandle) -> anyhow::Result<ReadTrace> {
    let file = BufReader::new(File::open(path)?);
    DESERIALIZE_THREAD_HANDLE.with(|h| h.borrow_mut().replace(handle));
    let mut lines = file.lines();
    let header = lines.next().expect("Empty trace")?;
    let mut notes = Vec::new();
    let config = read_config(&header, &mut notes)
        .map_err(|error| anyhow::anyhow!("config header: {error}"))?;
    let layout = lines.next().expect("Expected layout line")?;
    let lines: Vec<String> = lines.collect::<Result<_, _>>()?;
    let mut reader = LegacyReader::default();
    let mut windows = None;
    let mut skipped = BTreeMap::new();
    if let Some(rest) = lines.iter().find_map(|line| line.strip_prefix("Windows ")) {
        match read_windows_header(rest).map_err(|error| anyhow::anyhow!(error))? {
            WindowsHeader::Merged(store) => windows = Some(store),
            WindowsHeader::Fork { store, frames } => {
                windows = Some(store);
                reader.launch_frames = frames;
            }
            WindowsHeader::Unread => {
                let what =
                    "the fork's window-store header (the store is rebuilt from the launches)";
                *skipped.entry(what.to_string()).or_default() += 1;
            }
        }
    }
    let screens: Vec<CGRect> = lines
        .iter()
        .filter_map(|line| line.strip_prefix("Ev "))
        .filter_map(|rest| rest.split_once(' ').map(|(_, event)| event))
        .find(|event| event.starts_with("{\"SpaceStateChanged\""))
        .and_then(|event| serde_json::from_str::<Value>(event).ok())
        .and_then(|event| {
            let screens = event.get("SpaceStateChanged")?.get("screens")?.clone();
            serde_json::from_value::<Vec<ScreenInfo>>(screens).ok()
        })
        .map(|screens| screens.into_iter().map(|screen| screen.frame).collect())
        .unwrap_or_default();
    let layout = refresh_fork_float_positions(&layout, &reader.launch_frames, &screens);
    let layout = LayoutEngine::deserialize_snapshot_from_str(&layout)?;
    let mut trace = ReadTrace {
        config,
        layout,
        windows,
        transactions: None,
        inventory: None,
        lines: Vec::new(),
        skipped,
        notes,
    };
    for (number, line) in lines.into_iter().enumerate() {
        if line.trim().is_empty() || line.starts_with("Windows ") {
            continue;
        }
        if let Some(rest) = line.strip_prefix("Transactions ") {
            trace.transactions =
                Some(read_transactions_header(rest).map_err(|error| anyhow::anyhow!(error))?);
        } else if let Some(rest) = line.strip_prefix("Inventory ") {
            trace.inventory = Some(serde_json::from_str(rest)?);
        } else if let Some(rest) = line.strip_prefix("Out ") {
            trace.lines.push(TraceLine::Out(serde_json::from_str(rest)?));
        } else if let Some(rest) = line.strip_prefix("Ev ") {
            let (ms, event) = rest.split_once(' ').expect("Ev line without an event");
            let ms = ms.parse()?;
            match reader.read(event) {
                Ok(Recorded::Event(event)) => trace.lines.push(TraceLine::Event { ms, event }),
                Ok(Recorded::Skipped(what)) => {
                    *trace.skipped.entry(what.to_string()).or_default() += 1;
                    trace.lines.push(TraceLine::Skipped { ms });
                }
                Err(error) => {
                    anyhow::bail!("line {}: event does not deserialize: {error}", number + 3)
                }
            }
        } else if let Some(rest) = line.strip_prefix("Sys ") {
            trace.lines.push(TraceLine::Sys(serde_json::from_str(rest)?));
        } else if let Some(rest) = line.strip_prefix("Sys") {
            trace.lines.push(TraceLine::Sys(ron::de::from_str(rest)?));
        } else if line.starts_with("Act ") {
            // Off-reactor activity notes (event tap, app actors, resolver):
            // for humans reading the trace, inert on replay.
            continue;
        } else if line.starts_with("Flight ") {
            anyhow::bail!(
                "this is a flight-recorder dump (`rift execute trace dump`): it has no state \
                 header and is for reading, not replay"
            );
        } else {
            trace.lines.push(TraceLine::Event {
                ms: 0,
                event: ron::de::from_str(&line)?,
            });
        }
    }
    Ok(trace)
}

/// Replays a trace's events through a fresh reactor, handing each request
/// the reactor makes of an app to `on_request`. The system's recorded
/// answers are replayed too.
pub fn replay(
    path: &Path,
    mut on_request: impl FnMut(Span, Request) + Send + 'static,
) -> anyhow::Result<()> {
    let report = replay_trace_with(path, |span, request| on_request(span, request))?;
    tracing::info!(
        events = report.events,
        writes = report.writes.len(),
        violations = report.violations.len(),
        misses = report.misses.len(),
        skipped = ?report.skipped,
        load = ?report.load_notes,
        "Replay finished"
    );
    Ok(())
}

/// A frame rift wrote to a window during a replay.
#[derive(Debug, Clone, PartialEq)]
pub struct ReplayWrite {
    pub ms: u64,
    pub window: WindowId,
    pub frame: CGRect,
    /// Index of the trace line that caused it.
    pub event_index: usize,
    /// Written as the drag itself (a modifier move's frames), rather than
    /// laid out.
    pub interactive: bool,
}

/// What a replay did, and where it broke the rules.
#[derive(Debug, Default)]
pub struct ReplayReport {
    pub events: usize,
    /// Every request the reactor made of an app, by kind.
    pub requests: usize,
    pub request_kinds: std::collections::BTreeMap<String, usize>,
    /// Windows tracked and tiled/floating when the replay ended.
    pub final_windows: Vec<String>,
    pub writes: Vec<ReplayWrite>,
    /// Invariant violations, each naming the trace line it happened at.
    pub violations: Vec<String>,
    /// Questions the recording had no answer for. A replay with misses did
    /// not reproduce the recorded session; its verdict is not to be trusted.
    pub misses: Vec<String>,
    /// Questions answered by the next recorded answer of the same kind
    /// (float drift in a key). Informational.
    pub drifts: Vec<String>,
    /// The frames written live, from the recording.
    #[cfg(test)]
    pub live_writes: Vec<trace::OutLine>,
    /// Every change of a window's place (floating / tiled on which spaces),
    /// with the trace line that caused it.
    pub state_changes: Vec<String>,
    /// Where the replay stopped reproducing the recording: the first frame
    /// write the replay made that live did not, or live made that the replay
    /// did not. The recording is open-loop — the apps' and the window
    /// server's reactions in it are to live's writes — so from here on the
    /// recorded answers describe a run that no longer exists.
    pub diverged: Option<String>,
    /// Violations after the divergence. Reported, since they may still be
    /// telling, but not a verdict: the inputs that produced them are not
    /// ones this rift would have been given.
    pub after_divergence: Vec<String>,
    /// What was left out of the replay on purpose, and how often: events and
    /// headers the merged reactor has no equivalent for, and commands that
    /// act outside it (see `not_replayed`).
    pub skipped: BTreeMap<String, usize>,
    /// What the reader changed to load the trace: its config, read leniently
    /// (`read_config`). Empty for a trace this build reads as it is.
    pub load_notes: Vec<String>,
    /// The lines of the synthetic prelude (`prelude_lines`): the state live
    /// was in when the recording began, rebuilt. Live made none of the
    /// writes the reactor makes while it is rebuilt. Only the golden check
    /// reads it, and that is built for tests alone.
    #[cfg_attr(not(test), allow(dead_code))]
    pub prelude: Vec<usize>,
}

impl ReplayReport {
    #[cfg(test)]
    pub fn is_clean(&self) -> bool {
        // Once the replay has diverged from the recording, the code under
        // test is off the recorded script; questions the recording never
        // heard (a new query added since the fixture was recorded) are
        // expected there, and are reported rather than failed — the same
        // treatment post-divergence violations get.
        self.violations.is_empty() && (self.misses.is_empty() || self.diverged.is_some())
    }

    fn violation(&mut self, text: String) {
        if self.diverged.is_some() {
            self.after_divergence.push(text);
        } else {
            self.violations.push(text);
        }
    }
}

/// Commands a replay does not carry out, because they act outside the
/// reactor: on files (a save would overwrite whatever path the recording
/// machine saved to, the developer's own `layout.ron` included), on the
/// recording, or on the process. None of them changes what the reactor
/// knows, except a restore, which reads a file the trace does not carry.
fn not_replayed(event: &Event) -> Option<&'static str> {
    let Event::Command(Command::Reactor(command)) = event else {
        return None;
    };
    Some(match command {
        ReactorCommand::AutosaveLayout { .. } => "autosave_layout (writes a file)",
        ReactorCommand::SaveLayout { .. } => "save_layout (writes a file)",
        ReactorCommand::SaveAndExit => "save_and_exit (writes a file and exits)",
        ReactorCommand::DumpTrace { .. } => "dump_trace (writes a file)",
        ReactorCommand::RecordTrace { .. } => "record_trace (the recording itself)",
        ReactorCommand::RestoreLayout { .. } => "restore_layout (reads a file)",
        _ => return None,
    })
}

/// A recorded reactor accepted every inventory it was handed; the replayed
/// one only accepts the request it has in flight for that app, so answer
/// that one. With nothing in flight the placeholder stays and the reactor
/// discards the inventory as unsolicited, as it would live.
///
/// Only a trace from before tokens gets this. A trace whose inventories carry
/// live's tokens replays them as recorded: one this build recorded carries the
/// counter in its header (`InventoryHeader`), so the ids agree, and one the
/// fork recorded carries the fork's counter, which agrees with the replay's
/// only by chance. Answering those with the replay's own token as well was
/// tried, and moved no trace's divergence point in the corpus.
fn fill_legacy_inventory_token(reactor: &Reactor, event: &mut Event) {
    if let Event::WindowsDiscovered { pid, token, .. } = event
        && *token == LEGACY_INVENTORY_TOKEN
        && let Some(in_flight) = reactor.window_inventory_manager.in_flight.get(pid)
    {
        *token = *in_flight;
    }
}

/// A window the window server no longer has is no suitable app window:
/// `app_window_suitability` answers false for an id it does not know.
/// Upstream asks it as a window leaves a desktop ordered out, to tell a close
/// from a hide, where the fork asked `get_window`. A fork trace has only the
/// fork's last suitability answer, from while the window was still there, so
/// the merged reactor took every closed window for a hidden one and kept it
/// for the rest of the replay. From the moment the recording has the window
/// server not knowing the window, the suitability answer says so too.
fn answer_suitability_once_gone(answers: &mut Vec<SysLine>) {
    let asked: HashSet<(String, u64)> = answers
        .iter()
        .filter(|line| line.kind == "app_window_suitability")
        .map(|line| (line.key.clone(), line.ms))
        .collect();
    let gone: Vec<SysLine> = answers
        .iter()
        .filter(|line| line.kind == "get_window" && line.answer == "null")
        .filter(|line| !asked.contains(&(line.key.clone(), line.ms)))
        .map(|line| SysLine {
            kind: "app_window_suitability".to_string(),
            answer: "false".to_string(),
            ..line.clone()
        })
        .collect();
    answers.extend(gone);
}

/// The fork counted transaction ids per window, and the merged reactor
/// draws one sequence for every write, so a fork trace's echo of live's
/// write names an id the replay never sent. The reactor takes it for the
/// echo of an older write and keeps the replay's own pending, and a second
/// later LE-08 sends that write again to a window already there: every
/// arrange after it rewrote the windows in place. An echo landing the frame
/// the replay has pending answers it, as it answered live's, and is given
/// the replay's id; anything else is left to read as stale.
///
/// Only a trace whose transactions are the fork's gets this (their header
/// has no sequence). One this build recorded carries the sequence, and its
/// ids agree for as long as the runs do.
fn fill_legacy_echo_txid(reactor: &Reactor, event: &mut Event) {
    if let Event::WindowFrameChanged(wid, frame, Some(seen), Requested(true), _) = event
        && let Some(record) = reactor
            .state
            .windows
            .window(*wid)
            .and_then(|window| window.info.sys_id)
            .and_then(|wsid| reactor.transaction_manager.store.get(&wsid))
        && record.target().is_some_and(|target| echoes(target, *frame))
    {
        *seen = record.txid;
    }
}

/// Matches the replay's frame writes against the recording's, to find where
/// the two runs part.
struct LiveWrites {
    writes: Vec<(trace::OutLine, bool)>,
    /// The frame the replay last wrote to each window.
    last_replay: std::collections::HashMap<WindowId, CGRect>,
    /// The frame each window was last reported at: the recording's window
    /// store to begin with, then where each launch, inventory or creation
    /// first saw it, then every frame report.
    reported: std::collections::HashMap<WindowId, CGRect>,
}

impl LiveWrites {
    /// How far apart a replay write and its live counterpart may be: the
    /// replay writes at the event's time, live when the app thread got to it.
    const SLACK_MS: u64 = 500;

    fn new(writes: &[trace::OutLine], reactor: &Reactor) -> Self {
        Self {
            writes: writes.iter().map(|write| (write.clone(), false)).collect(),
            last_replay: std::collections::HashMap::new(),
            reported: reactor
                .state
                .windows
                .iter_windows()
                .map(|(wid, state)| (wid, state.frame_monotonic))
                .collect(),
        }
    }

    /// A replay write: the live write it reproduces is matched off, or the
    /// runs have parted.
    fn on_replay_write(&mut self, write: &ReplayWrite, report: &mut ReplayReport) {
        let position_only = write.frame.size.width < 0.0;
        if !position_only {
            self.last_replay.insert(write.window, write.frame);
        }
        if report.diverged.is_some() {
            return;
        }
        // A write that puts a window where it already is changes nothing
        // for the app or the window server; live not making it (the replay
        // lays out at its synthetic launch, live had long since) does not
        // part the runs.
        if self
            .reported
            .get(&write.window)
            .is_some_and(|reported| reported.same_as(write.frame))
        {
            return;
        }
        let matches = |live: &trace::OutLine| {
            live.pid == write.window.pid
                && live.idx == write.window.idx.get()
                && live.ms.abs_diff(write.ms) <= Self::SLACK_MS
                && (live.frame.0 - write.frame.origin.x).abs() <= 1.0
                && (live.frame.1 - write.frame.origin.y).abs() <= 1.0
                && (position_only
                    || ((live.frame.2 - write.frame.size.width).abs() <= 1.0
                        && (live.frame.3 - write.frame.size.height).abs() <= 1.0))
        };
        // The nearest in time, not the first: a recording of a bounce has
        // the same frame written every few hundred milliseconds.
        if let Some((_, matched)) = self
            .writes
            .iter_mut()
            .filter(|(live, matched)| !*matched && matches(live))
            .min_by_key(|(live, _)| live.ms.abs_diff(write.ms))
        {
            *matched = true;
            return;
        }
        let nearest = self
            .writes
            .iter()
            .filter(|(live, matched)| {
                !*matched
                    && live.pid == write.window.pid
                    && live.idx == write.window.idx.get()
                    && live.ms.abs_diff(write.ms) <= Self::SLACK_MS
            })
            .map(|(live, _)| {
                format!(
                    "({},{} {}x{}) @{}ms",
                    live.frame.0, live.frame.1, live.frame.2, live.frame.3, live.ms
                )
            })
            .next()
            .unwrap_or_else(|| "nothing".to_string());
        report.diverged = Some(format!(
            "line {} @{}ms: replay wrote ({},{} {}x{}) to {:?}; live wrote {nearest}",
            write.event_index,
            write.ms,
            write.frame.origin.x,
            write.frame.origin.y,
            write.frame.size.width,
            write.frame.size.height,
            write.window
        ));
    }

    /// An app's acknowledgement of a write (`requested`) is the echo of
    /// live's write. One that lands a frame the replay never sent is the
    /// recording answering a run this is not.
    fn on_event(&mut self, index: usize, ms: u64, event: &Event, report: &mut ReplayReport) {
        // Where a window was first seen is where it is until it reports
        // otherwise: a write that keeps it there changes nothing.
        let seen: &[(WindowId, WindowInfo)] = match event {
            Event::ApplicationLaunched { visible_windows, .. } => visible_windows,
            Event::WindowsDiscovered { new, .. } => new,
            _ => &[],
        };
        for (wid, info) in seen {
            self.reported.entry(*wid).or_insert(info.frame);
        }
        if let Event::WindowCreated(wid, info, ..) = event {
            self.reported.entry(*wid).or_insert(info.frame);
        }
        let Event::WindowFrameChanged(wid, frame, _, requested, _) = event else {
            return;
        };
        self.reported.insert(*wid, *frame);
        if report.diverged.is_some() || !requested.0 {
            return;
        }
        let sent = self.last_replay.get(wid);
        // Origin, and a size no larger than asked for: an app may refuse
        // to grow to its slot, never to move somewhere else.
        let echoes = sent.is_some_and(|sent| echoes(*sent, *frame));
        if !echoes {
            report.diverged = Some(format!(
                "line {index} @{ms}ms: {wid:?} acknowledged a write of ({},{} {}x{}); the replay last wrote {}",
                frame.origin.x,
                frame.origin.y,
                frame.size.width,
                frame.size.height,
                sent.map_or("nothing".to_string(), |sent| format!(
                    "({},{} {}x{})",
                    sent.origin.x, sent.origin.y, sent.size.width, sent.size.height
                ))
            ));
        }
    }

    /// Time has passed: a live write the replay has not reproduced by now
    /// is one it is not going to.
    fn at(&mut self, ms: u64, index: usize, report: &mut ReplayReport) {
        if report.diverged.is_some() {
            return;
        }
        if let Some((live, _)) = self
            .writes
            .iter()
            .find(|(live, matched)| !*matched && live.ms + Self::SLACK_MS < ms)
        {
            report.diverged = Some(format!(
                "line {index} @{ms}ms: live wrote ({},{} {}x{}) to {}:{} @{}ms and the replay did not",
                live.frame.0, live.frame.1, live.frame.2, live.frame.3, live.pid, live.idx, live.ms
            ));
        }
    }
}

/// Whether an app's report of `frame` answers a write of `sent`: the origin,
/// and a size no larger than asked for.
fn echoes(sent: CGRect, frame: CGRect) -> bool {
    (sent.origin.x - frame.origin.x).abs() <= 1.0
        && (sent.origin.y - frame.origin.y).abs() <= 1.0
        && frame.size.width <= sent.size.width + 1.0
        && frame.size.height <= sent.size.height + 1.0
}

/// Replays a trace and checks the invariants every window manager must keep
/// whatever the apps and the window server do:
///
/// 1. No frame is written to a window while the user is dragging it — from
///    the moment the button goes down, not from the app's first report of
///    the drag, which can trail the window server's hand-off of the window
///    to the other display. Judged when the button comes up, once the
///    windows the user was moving are known. A modifier move's own frames
///    are the drag, not a write against it.
/// 2. No empty (0x0) frame is ever written.
/// 3. A window is in at most one place: one tree, or floating — never both,
///    never two trees.
/// 4. A window is not bounced between displays: two writes of the same
///    window to different displays within 1.5 seconds, with no button
///    release and no command in between, is rift moving it on its own.
/// 5. A floating window is written a frame only on a command's behalf.
#[cfg(test)]
pub fn replay_trace(path: &Path) -> anyhow::Result<ReplayReport> {
    replay_trace_with(path, |_, _| {})
}

fn replay_trace_with(
    path: &Path,
    mut on_request: impl FnMut(Span, Request),
) -> anyhow::Result<ReplayReport> {
    let (tx, mut rx) = actor::channel();
    let ReadTrace {
        config,
        layout,
        windows,
        transactions,
        inventory,
        lines,
        skipped,
        notes,
    } = read_trace_with_handle(path, AppThreadHandle::new_for_test(tx))?;
    let mut answers: Vec<SysLine> = lines
        .iter()
        .filter_map(|line| match line {
            TraceLine::Sys(sys) => Some(sys.clone()),
            _ => None,
        })
        .collect();
    // Upstream asks for a window's metadata and whether it is a native
    // transient in one question, where the fork asked for the metadata
    // alone. A trace recorded before the merge answers the new question with
    // its answer to the old one; the fork never took a window for a
    // transient on the window server's word.
    if !answers.iter().any(|line| line.kind == "get_window_with_transient") {
        let derived: Vec<SysLine> = answers
            .iter()
            .filter(|line| line.kind == "get_window")
            .map(|line| SysLine {
                kind: "get_window_with_transient".to_string(),
                answer: if line.answer == "null" {
                    line.answer.clone()
                } else {
                    format!("[{},false]", line.answer)
                },
                ..line.clone()
            })
            .collect();
        answers.extend(derived);
    }
    // Recorded by the fork, which asked other questions at other moments.
    if inventory.is_none() {
        answer_suitability_once_gone(&mut answers);
    }
    // The button state is in the event stream — the tap reports drags only
    // while it is down — but the recording has answers only for the moments
    // live happened to ask. A question asked between two of those (a space
    // change 30 ms before the first frame report of a drag) would get the
    // stale earlier answer, and rift's handling of the drag would differ
    // from live's. Synthesise the state from the events instead.
    let mut button_down = false;
    for line in &lines {
        let TraceLine::Event { ms, event } = line else {
            continue;
        };
        let down = match event {
            Event::DragMotion(_) | Event::ModifierMouseDown { .. } => true,
            Event::MouseUp(_) | Event::MouseMoved(_) => false,
            _ => continue,
        };
        if down != button_down {
            button_down = down;
            let state = if down {
                MouseState::Down
            } else {
                MouseState::Up
            };
            answers.push(SysLine {
                ms: *ms,
                kind: "mouse_state".to_string(),
                key: "null".to_string(),
                answer: (state as u8).to_string(),
            });
        }
    }
    answers.sort_by_key(|line| line.ms);
    // The synthetic prelude's lines, found in the order they were recorded.
    let prelude = prelude_lines(&lines);
    let lines = hold_prelude_snapshot(lines, &prelude);
    let live_writes: Vec<trace::OutLine> = lines
        .iter()
        .filter_map(|line| match line {
            TraceLine::Out(out) => Some(out.clone()),
            _ => None,
        })
        .collect();
    trace::begin_replay(answers);
    let (broadcast_tx, _) = actor::channel();
    // As at startup: a loaded engine is finished with the live config.
    let mut layout = layout;
    layout
        .finish_loading(&config.virtual_workspaces, &config.settings.layout)
        .map_err(|error| anyhow::anyhow!("layout header: {error}"))?;
    let mut reactor = Reactor::new(config, layout, Record::new(None), broadcast_tx, None, false);
    // A snapshot read back is a restore, and every window it adopts is
    // given the standing of a manual floating choice (`adopt_saved_window`).
    // The header's store says which choices the user had actually made; put
    // them back once the synthetic launches have adopted every window.
    let mut choices: Option<Vec<(WindowId, Option<bool>)>> = None;
    if let Some(windows) = windows {
        choices = Some(
            windows
                .iter_windows()
                .map(|(wid, _)| (wid, windows.user_floating(wid)))
                .collect(),
        );
        reactor.state.windows = windows;
    }
    let transactions = transactions.unwrap_or_else(|| {
        // A trace from before the header carried transactions: the first
        // id each app echoes back is the one live had last sent, so start
        // each window there.
        let mut seeded = HashSet::default();
        let mut entries = Vec::new();
        for line in &lines {
            if let TraceLine::Event {
                event: Event::WindowFrameChanged(wid, _, Some(seen), ..),
                ..
            } = line
                && seeded.insert(*wid)
                && let Some(wsid) =
                    reactor.state.windows.window(*wid).and_then(|state| state.info.sys_id)
            {
                entries.push(TxSnapshotEntry {
                    window: wsid,
                    txid: *seen,
                    target: None,
                    observed: None,
                    failed: false,
                });
            }
        }
        TxSnapshot { sequence: None, entries }
    });
    reactor.transaction_manager.store.restore(&transactions);
    let legacy_txids = transactions.sequence.is_none();
    if let Some(inventory) = &inventory {
        inventory.apply(&mut reactor.window_inventory_manager);
    }
    let mut live = LiveWrites::new(&live_writes, &reactor);
    let mut report = ReplayReport {
        #[cfg(test)]
        live_writes,
        skipped,
        load_notes: notes,
        prelude: prelude.clone(),
        ..ReplayReport::default()
    };
    let mut checker = Checker::default();
    // `RIFT_REPLAY_WATCH=<window idx>`: after every event, where that window
    // is — which trees hold it and which space it is assigned to. For
    // chasing a window that two trees are fighting over.
    let watched = std::env::var("RIFT_REPLAY_WATCH").ok().and_then(|s| s.parse::<u32>().ok());
    // The synthetic events a recording opens with (see `record_trace`),
    // which bring the reactor to the state live was in.
    let mut in_prelude = true;
    let mut prelude_start: Option<usize> = None;

    for (index, line) in lines.into_iter().enumerate() {
        let (ms, event) = match line {
            TraceLine::Event { ms, event } => (ms, Some(event)),
            TraceLine::Skipped { ms } => (ms, None),
            TraceLine::Sys(_) | TraceLine::Out(_) => continue,
        };
        let prelude = in_prelude && prelude.contains(&index);
        if in_prelude && !prelude {
            in_prelude = false;
            // The prelude's arrange writes every window to where it already
            // is: live never made those writes, and no app will answer them.
            // Left pending, each would make the reactor read the window's next
            // report as the echo of a write in flight; the store goes back to
            // what live had.
            reactor.transaction_manager.store.restore(&transactions);
            if let Some(choices) = choices.take() {
                for (wid, floating) in choices {
                    if reactor.state.windows.contains_window(wid) {
                        reactor.state.windows.restore_user_floating(wid, floating);
                    }
                }
            }
            // The state the prelude built, as of its first line: what live
            // was in when the recording began.
            if let Some(first) = prelude_start {
                checker.after_event(first, &reactor, &mut report);
            }
        }
        trace::replay_set_now(ms);
        live.at(ms, index, &mut report);
        report.events += 1;
        let Some(event) = event else {
            checker.after_event(index, &reactor, &mut report);
            continue;
        };
        live.on_event(index, ms, &event, &mut report);
        checker.index = index;
        checker.before(&event, &reactor, &mut report);
        let dropping = matches!(event, Event::MouseUp(_)).then(|| {
            let source = reactor.drag_manager.actor.source();
            format!(
                "line {index}: drop: in drag {:?}, session {:?}",
                source.map(|source| source.window),
                source.map(|source| (source.window, source.origin_space, source.current_space))
            )
        });
        if let Some(what) = not_replayed(&event) {
            *report.skipped.entry(format!("command {what}")).or_default() += 1;
            checker.after_event(index, &reactor, &mut report);
            continue;
        }
        // Live, a drag's pointer reaches the reactor only while it owns a
        // drag (`handle_thread_event`); the fork's recorder took every
        // sample of a held button.
        if matches!(event, Event::DragMotion(_)) && !reactor.drag_manager.actor.is_active() {
            checker.after_event(index, &reactor, &mut report);
            continue;
        }
        let mut event = event;
        fill_legacy_inventory_token(&reactor, &mut event);
        if legacy_txids {
            fill_legacy_echo_txid(&reactor, &mut event);
        }
        let event_name = watched.map(|_| format!("{event:?}").chars().take(90).collect::<String>());
        // As live hands it every event: through the topology quarantine and
        // the fast paths, and with the window store's invariants asserted.
        reactor.handle_loop_event(event);
        if let Some(idx) = watched
            && let Some(wid) = reactor
                .state
                .windows
                .iter_windows()
                .map(|(wid, _)| wid)
                .find(|wid| wid.idx.get() == idx)
        {
            eprintln!(
                "watch line {index} @{ms}ms {} => tiled_on={:?} assigned={:?} floating={}",
                event_name.unwrap_or_default(),
                tiled_spaces(&reactor, wid).iter().map(|space| space.get()).collect::<Vec<_>>(),
                reactor.assigned_space_for_window_id(wid).map(|s| s.get()),
                reactor.layout_manager.layout_engine.is_window_floating(wid)
            );
        }
        if let Some(note) = dropping {
            report.state_changes.push(note);
        }
        while let Ok((span, request)) = rx.try_recv() {
            report.requests += 1;
            let name = format!("{request:?}");
            let name = name.split(['(', ' ', '{']).next().unwrap_or("").to_string();
            *report.request_kinds.entry(name).or_default() += 1;
            for (window, frame, interactive) in frames_in_request(&request) {
                let write = ReplayWrite {
                    ms,
                    window,
                    frame,
                    event_index: index,
                    interactive,
                };
                live.on_replay_write(&write, &mut report);
                checker.on_write(&write, &reactor, &mut report);
                report.writes.push(write);
            }
            on_request(span, request);
        }
        // The prelude rebuilds what live already had, through states live was
        // never in (a float the snapshot restores is tiled until its launch
        // adopts it), so neither its steps nor its verdicts are the trace's.
        if prelude {
            prelude_start.get_or_insert(index);
        } else {
            checker.after_event(index, &reactor, &mut report);
        }
    }
    if in_prelude && let Some(first) = prelude_start {
        checker.after_event(first, &reactor, &mut report);
    }
    (report.misses, report.drifts) = trace::end_replay();
    let engine = &reactor.layout_manager.layout_engine;
    let mut spaces: Vec<_> = reactor.iter_active_spaces().collect();
    spaces.sort_unstable();
    report.final_windows.push(format!(
        "active spaces {:?}, screens {}, workspaces {:?}",
        spaces,
        reactor.space_state.screens.len(),
        spaces
            .iter()
            .map(|space| (
                space.get(),
                engine.workspaces().active_workspace(*space).is_some()
            ))
            .collect::<Vec<_>>()
    ));
    for (wid, state) in reactor.state.windows.iter_windows() {
        let tiled = tiled_spaces(&reactor, wid);
        report.final_windows.push(format!(
            "{wid:?} {:?} admitted={} floating={} tiled_on={tiled:?}",
            state.info.title.chars().take(20).collect::<String>(),
            state.is_admitted(),
            engine.is_window_floating(wid)
        ));
    }
    Ok(report)
}

/// The synthetic prelude a recording opens with (`record_trace`), with its
/// space snapshot moved after the launches, in the same line slots so every
/// line keeps its number.
///
/// The header's layout is read back as a restore: each window waits as a
/// saved one until its app's launch adopts it. Given the displays first, the
/// reactor lays out each desktop at every launch, with only the windows
/// adopted so far, and writes frames live never did. Before its first
/// snapshot it arranges nothing, so it adopts every window first and lays
/// each desktop out once, as it was.
fn hold_prelude_snapshot(mut lines: Vec<TraceLine>, prelude: &[usize]) -> Vec<TraceLine> {
    let is_launch = |line: &TraceLine| {
        matches!(line, TraceLine::Event {
            event: Event::ApplicationLaunched { .. },
            ..
        })
    };
    let Some(last_launch) = prelude.iter().rposition(|index| is_launch(&lines[*index])) else {
        return lines;
    };
    let first_launch = prelude.iter().position(|index| is_launch(&lines[*index])).unwrap_or(0);
    if first_launch == 0 {
        return lines;
    }
    // Rotate the snapshots ahead of the first launch to just after the last.
    let slots = &prelude[..=last_launch];
    let mut taken: Vec<TraceLine> = slots
        .iter()
        .map(|index| std::mem::replace(&mut lines[*index], TraceLine::Skipped { ms: 0 }))
        .collect();
    taken.rotate_left(first_launch);
    for (index, line) in slots.iter().zip(taken) {
        lines[*index] = line;
    }
    lines
}

/// The lines of the synthetic prelude a recording opens with
/// (`record_trace`): the space snapshot, the launch of every app the reactor
/// knew, in pid order, which app was in front and which window had the
/// window server's focus, all written the moment the recording began. A
/// recording begun as rift starts has the snapshot alone, and its first
/// launches are the real ones that follow.
fn prelude_lines(lines: &[TraceLine]) -> Vec<usize> {
    // Written back to back; a real event comes later.
    const WITHIN_MS: u64 = 5;
    let mut prelude = Vec::new();
    let mut stage = 0;
    let mut last_pid = None;
    let mut start = None;
    for (index, line) in lines.iter().enumerate() {
        let TraceLine::Event { ms, event } = line else {
            continue;
        };
        if *ms > *start.get_or_insert(*ms) + WITHIN_MS {
            break;
        }
        let next = match event {
            Event::SpaceStateChanged(_) if stage == 0 => 1,
            Event::ApplicationLaunched { pid, .. }
                if stage == 1 && last_pid.is_none_or(|last| *pid > last) =>
            {
                last_pid = Some(*pid);
                1
            }
            Event::ApplicationGloballyActivated(_) if (1..2).contains(&stage) => 2,
            Event::WindowServerFocusChanged(..) if (1..3).contains(&stage) => 3,
            _ => break,
        };
        stage = next;
        prelude.push(index);
    }
    prelude
}

/// The shown desktops whose tree has `window` as a leaf taking part in the
/// layout: what the fork called tiled on a space. A leaf set aside (a
/// minimized or fullscreen window keeping its slot) is not tiled anywhere.
fn tiled_spaces(reactor: &Reactor, window: WindowId) -> Vec<SpaceId> {
    let workspaces = reactor.layout_manager.layout_engine.workspaces();
    let mut spaces: Vec<SpaceId> = reactor
        .iter_active_spaces()
        .filter(|space| {
            workspaces
                .active_workspace(*space)
                .and_then(|id| workspaces.workspaces.get(id))
                .is_some_and(|workspace| {
                    workspace.active_layout().is_some_and(|layout| {
                        workspace.layout_system.contains_window(layout, window)
                    }) && workspace.layout_system.window_participates(window)
                })
        })
        .collect();
    spaces.sort_unstable();
    spaces
}

/// The frames a request writes, and whether they are a drag's own: a
/// position-only write is marked by a negative size.
fn frames_in_request(request: &Request) -> Vec<(WindowId, CGRect, bool)> {
    let position_only = |frame: CGRect| CGRect::new(frame.origin, CGSize::new(-1.0, -1.0));
    match request {
        Request::SetWindowFrames(frames, _, mode, _, _) => frames
            .iter()
            .map(|(wid, frame)| {
                let frame = match mode {
                    FrameMode::Full => *frame,
                    FrameMode::Position => position_only(*frame),
                };
                (*wid, frame, false)
            })
            .collect(),
        Request::InteractiveFramesPending(queue) => {
            let mut frames = Vec::new();
            queue.drain_with(|wid, frame, set_size, _, _, _, _| {
                let frame = if set_size {
                    frame
                } else {
                    position_only(frame)
                };
                frames.push((wid, frame, true));
            });
            frames.sort_by_key(|(wid, ..)| *wid);
            frames
        }
        _ => Vec::new(),
    }
}

#[derive(Default)]
struct Checker {
    /// Last seen (floating, tiled-on) per window, to report changes.
    places: std::collections::HashMap<WindowId, (bool, Vec<SpaceId>)>,
    /// The frame each window last reported itself at.
    reported: std::collections::HashMap<WindowId, CGRect>,
    /// Index of the last command event; a float may be written a new frame
    /// only on a command's behalf.
    last_command: Option<usize>,
    index: usize,
    /// The window the user is dragging: from the first frame report with the
    /// button down until the button comes up.
    dragging: Option<WindowId>,
    /// Frame writes since the button went down, judged when it comes up.
    button_down_writes: Option<Vec<ReplayWrite>>,
    /// Windows the app reported moving with the button down, since it went
    /// down.
    moved_by_user: std::collections::HashSet<WindowId>,
    /// The last write per window: (ms, index of the display the frame's
    /// centre landed on, epoch).
    last_write: std::collections::HashMap<WindowId, (u64, usize, usize)>,
    /// Bumped by every button release and every command — the only things
    /// that may legitimately put a window on another display.
    epoch: usize,
    /// The windows a drop just released and the event index of the release.
    /// The drop itself may write the dragged float once — a seam-straddling
    /// drop is finished onto one display — and invariant 5 must not read
    /// that as rift moving a float on its own.
    recent_drop: Option<(std::collections::HashSet<WindowId>, usize)>,
}

impl Checker {
    fn before(&mut self, event: &Event, reactor: &Reactor, report: &mut ReplayReport) {
        match event {
            Event::WindowFrameChanged(wid, frame, _, _, mouse) => {
                self.reported.insert(*wid, *frame);
                if *mouse == Some(MouseState::Down) {
                    self.dragging = Some(*wid);
                    self.moved_by_user.insert(*wid);
                    self.button_down_writes.get_or_insert_with(Vec::new);
                }
            }
            Event::DragMotion(_) | Event::ModifierMouseDown { .. } => {
                self.button_down_writes.get_or_insert_with(Vec::new);
            }
            Event::MouseUp(_) | Event::MouseMoved(_) => self.button_released(reactor, report),
            Event::Command(_) => {
                self.last_command = Some(self.index);
                self.epoch += 1;
            }
            _ => {}
        }
    }

    /// 1. Which window the user was moving is known for certain only once
    ///    the button is up: the app's first report of the drag can trail
    ///    the window server's hand-off of the window to the other display
    ///    by tens of milliseconds, and a write in that gap is the one that
    ///    yanks the window out from under the cursor.
    fn button_released(&mut self, reactor: &Reactor, report: &mut ReplayReport) {
        self.dragging = None;
        let Some(writes) = self.button_down_writes.take() else {
            return;
        };
        self.epoch += 1;
        let mut moved = std::mem::take(&mut self.moved_by_user);
        moved.extend(reactor.drag_manager.actor.source().map(|source| source.window));
        self.recent_drop = Some((moved.clone(), self.index));
        for write in writes {
            if moved.contains(&write.window) {
                report.violation(format!(
                    "line {}: wrote {:?} to {:?} while the button was down on it (the app reported the drag only later)",
                    write.event_index, write.frame, write.window
                ));
            }
        }
    }

    fn on_write(&mut self, write: &ReplayWrite, reactor: &Reactor, report: &mut ReplayReport) {
        if write.interactive {
            // The drag's own frames, which follow the pointer by design.
        } else if self.dragging == Some(write.window) {
            report.violation(format!(
                "line {}: wrote {:?} to {:?} while the user was dragging it (reactor drag session: {:?})",
                write.event_index,
                write.frame,
                write.window,
                reactor.drag_manager.actor.source().map(|source| source.window)
            ));
        } else if let Some(writes) = &mut self.button_down_writes {
            writes.push(write.clone());
        }
        if write.frame.size.width == 0.0 || write.frame.size.height == 0.0 {
            report.violation(format!(
                "line {}: wrote an empty frame {:?} to {:?}",
                write.event_index, write.frame, write.window
            ));
        }
        if write.frame.size.width < 0.0 {
            return;
        }
        // 5. A float is where the app says it is. Rift writes it a frame only
        //    on a command's behalf (toggle, placement, resize). Anything else
        //    is rift moving a floating window on its own — a remembered frame,
        //    a centring — which is what "my float jumped" always was.
        let floating = reactor.layout_manager.layout_engine.is_window_floating(write.window);
        let commanded = self.last_command.is_some_and(|at| write.event_index <= at + 2);
        let dropped = write.interactive
            || self.recent_drop.as_ref().is_some_and(|(set, at)| {
                set.contains(&write.window) && write.event_index <= at + 2
            });
        if floating
            && !commanded
            && !dropped
            && self
                .reported
                .get(&write.window)
                .is_some_and(|reported| !reported.same_as(write.frame))
        {
            report.violation(format!(
                "line {}: moved floating window {:?} to {:?} without a command (it reported itself at {:?})",
                write.event_index,
                write.window,
                write.frame,
                self.reported.get(&write.window)
            ));
        }
        // 4. Which display the window server has the window on is no
        //    defence: the server's report lags rift's own writes, and
        //    following it is exactly how the bounce happens.
        let centre = write.frame.mid();
        let Some(display) = reactor
            .space_state
            .screens
            .iter()
            .position(|screen| screen.frame.contains(centre))
        else {
            return;
        };
        if let Some(&(ms, previous, epoch)) = self.last_write.get(&write.window)
            && epoch == self.epoch
            && previous != display
            && write.ms.saturating_sub(ms) <= 1500
        {
            report.violation(format!(
                "line {}: moved {:?} from display {previous} (written @{ms}ms) to display {display} (@{}ms) with no button release or command in between",
                write.event_index, write.window, write.ms
            ));
        }
        self.last_write.insert(write.window, (write.ms, display, self.epoch));
    }

    fn after_event(&mut self, index: usize, reactor: &Reactor, report: &mut ReplayReport) {
        self.index = index;
        let engine = &reactor.layout_manager.layout_engine;
        for (wid, _) in reactor.state.windows.iter_windows() {
            let tiled_in = tiled_spaces(reactor, wid);
            let floating = engine.is_window_floating(wid);
            let place = (floating, tiled_in.clone());
            if self.places.get(&wid) != Some(&place) {
                report.state_changes.push(format!(
                    "line {index}: {wid:?} floating={floating} tiled_on={tiled_in:?}"
                ));
                self.places.insert(wid, place);
            }
            if tiled_in.len() > 1 {
                report.violation(format!(
                    "line {index}: {wid:?} is tiled on two spaces at once: {tiled_in:?}"
                ));
            }
            if floating && !tiled_in.is_empty() {
                report.violation(format!(
                    "line {index}: {wid:?} is floating and tiled on {tiled_in:?} at once"
                ));
            }
        }
    }
}

/// Every trace under `tests/traces` must replay cleanly.
#[cfg(test)]
mod trace_tests {
    use super::*;

    /// What a replay did, for a human: run with `-- --nocapture`.
    fn print_report(name: &str, report: &ReplayReport) {
        eprintln!(
            "{name}: {} events, {} requests {:?}, {} frame writes, {} violations ({} after divergence), {} unanswered, {} drifted, skipped {:?}\n  final: {}",
            report.events,
            report.requests,
            report.request_kinds,
            report.writes.len(),
            report.violations.len(),
            report.after_divergence.len(),
            report.misses.len(),
            report.drifts.len(),
            report.skipped,
            report.final_windows.join("\n         ")
        );
        for note in &report.load_notes {
            eprintln!("  load: {note}");
        }
        for write in &report.writes {
            eprintln!(
                "  replay write @{}ms line {}: {:?} <- ({},{} {}x{}){}",
                write.ms,
                write.event_index,
                write.window,
                write.frame.origin.x,
                write.frame.origin.y,
                write.frame.size.width,
                write.frame.size.height,
                if write.interactive { " (drag)" } else { "" }
            );
        }
        for change in &report.state_changes {
            eprintln!("  {change}");
        }
        for violation in &report.violations {
            eprintln!("  violation: {violation}");
        }
        if let Some(diverged) = &report.diverged {
            eprintln!("  diverged from the recording: {diverged}");
            for violation in &report.after_divergence {
                eprintln!("  after divergence: {violation}");
            }
        }
        for write in &report.live_writes {
            eprintln!(
                "  live   write @{}ms: {}:{} <- ({},{} {}x{})",
                write.ms,
                write.pid,
                write.idx,
                write.frame.0,
                write.frame.1,
                write.frame.2,
                write.frame.3
            );
        }
        for miss in &report.misses {
            eprintln!("  unanswered: {miss}");
        }
    }

    /// `RIFT_REPLAY_TRACE=<path>`: replay one trace from anywhere and print
    /// what it did, for reading a divergence (`-- --nocapture`). Unset, it
    /// does nothing.
    #[test]
    fn replay_one_trace() {
        let Ok(path) = std::env::var("RIFT_REPLAY_TRACE") else {
            return;
        };
        let path = Path::new(&path);
        let report = replay_trace(path).expect("trace replays");
        print_report(&path.display().to_string(), &report);
    }

    #[test]
    fn recorded_traces_replay_cleanly() {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/traces");
        let Ok(entries) = std::fs::read_dir(&dir) else {
            return;
        };
        let mut failures = Vec::new();
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|e| e.to_str()) != Some("trace") {
                continue;
            }
            let report = replay_trace(&path).expect("trace replays");
            let name = path.file_name().unwrap().to_string_lossy();
            print_report(&name, &report);
            if !report.is_clean() {
                failures.push(format!(
                    "{}:\n  violations:\n    {}\n  unanswered questions:\n    {}",
                    path.display(),
                    report.violations.join("\n    "),
                    report.misses.join("\n    ")
                ));
            }
        }
        assert!(failures.is_empty(), "\n{}", failures.join("\n"));
    }

    /// Every fixture's window-store header is the fork's, and converts. A
    /// header that does not is dropped quietly and the replay rebuilds the
    /// store from the launches, so a field added to the merged store and
    /// missed by the conversion parted nine traces at their prelude before
    /// anything said why.
    #[test]
    fn every_fixtures_fork_window_store_header_converts() {
        let dir = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/traces");
        let Ok(entries) = std::fs::read_dir(&dir) else {
            return;
        };
        let mut read = 0;
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|e| e.to_str()) != Some("trace") {
                continue;
            }
            let text = std::fs::read_to_string(&path).expect("a fixture reads");
            let Some(header) = text.lines().find_map(|line| line.strip_prefix("Windows ")) else {
                continue;
            };
            let name = path.file_name().unwrap().to_string_lossy().into_owned();
            match read_windows_header(header) {
                Ok(WindowsHeader::Fork { store, frames }) => {
                    assert!(store.iter_windows().next().is_some(), "{name}: no windows");
                    assert!(!frames.is_empty(), "{name}: no frames for the launches");
                }
                Ok(WindowsHeader::Merged(_)) => panic!("{name}: a fork header read as merged"),
                Ok(WindowsHeader::Unread) => panic!("{name}: the fork's store did not convert"),
                Err(error) => panic!("{name}: {error}"),
            }
            read += 1;
        }
        assert!(read > 0, "no fixture has a window-store header");
    }

    /// A fork trace's echo of live's write names the fork's per-window id,
    /// never the replay's. One landing the frame the replay has pending, or
    /// smaller where an app would not grow, answers that write and takes its
    /// id; one landing anywhere else is left to read as stale, and a report
    /// that is no echo is not touched.
    #[test]
    fn a_fork_echo_of_the_pending_write_is_given_its_id() {
        use crate::actor::reactor::testing::{make_windows, test_context};
        use crate::actor::reactor::transaction_manager::TransactionId;

        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1200., 1000.));
        let (mut apps, mut reactor) = test_context();
        apps.make_app_and_settle_on_screen(
            &mut reactor,
            screen,
            SpaceId::new(1),
            1,
            make_windows(1),
        );
        let wid = WindowId::new(1, 1);
        let target = CGRect::new(CGPoint::new(10., 20.), CGSize::new(300., 400.));
        let wsid = reactor.state.windows.window(wid).and_then(|w| w.info.sys_id);
        let pending = reactor.transaction_manager.begin(wsid.expect("a server id"), target);
        let fork = TransactionId::new(pending.get() + 40);
        let seen = |frame: CGRect, requested: bool| {
            let mut event =
                Event::WindowFrameChanged(wid, frame, Some(fork), Requested(requested), None);
            fill_legacy_echo_txid(&reactor, &mut event);
            match event {
                Event::WindowFrameChanged(_, _, seen, ..) => seen,
                _ => unreachable!(),
            }
        };
        assert_eq!(seen(target, true), Some(pending));
        let narrower = CGRect::new(target.origin, CGSize::new(250., 400.));
        assert_eq!(seen(narrower, true), Some(pending), "an app that would not grow");
        let elsewhere = CGRect::new(CGPoint::new(500., 20.), target.size);
        assert_eq!(seen(elsewhere, true), Some(fork));
        assert_eq!(seen(target, false), Some(fork), "an AX notification is no echo");
    }

    /// The fork asked `get_window` where upstream asks
    /// `app_window_suitability`; once a fork recording has the window server
    /// not knowing a window, it is no suitable app window either, unless the
    /// recording itself said otherwise at that moment.
    #[test]
    fn a_window_the_recording_saw_go_is_no_suitable_app_window() {
        let line = |ms, kind: &str, key: &str, answer: &str| SysLine {
            ms,
            kind: kind.to_string(),
            key: key.to_string(),
            answer: answer.to_string(),
        };
        let mut answers = vec![
            line(10, "app_window_suitability", "704", "true"),
            line(20, "get_window", "704", "null"),
            line(30, "get_window", "706", "null"),
            line(30, "app_window_suitability", "706", "true"),
            line(40, "get_window", "701", "{}"),
        ];
        answer_suitability_once_gone(&mut answers);
        let suitability: Vec<(u64, &str, &str)> = answers
            .iter()
            .filter(|line| line.kind == "app_window_suitability")
            .map(|line| (line.ms, line.key.as_str(), line.answer.as_str()))
            .collect();
        assert_eq!(suitability, [
            (10, "704", "true"),
            (30, "706", "true"),
            (20, "704", "false")
        ]);
    }

    /// A trace started mid-session replays from the reactor's own state. Its
    /// header carries the window store, the transactions and the inventory
    /// bookkeeping, and a layout written against that store, so every tiled
    /// window is still in its tree when the header is read back, and the
    /// replay writes what live wrote: it never parts from the recording.
    #[test]
    fn a_trace_started_mid_session_replays_from_the_reactors_own_state() {
        use crate::actor::reactor::testing::{make_windows, test_context};
        use crate::layout_engine::LayoutCommand;

        let screen = CGRect::new(CGPoint::new(0., 0.), CGSize::new(1200., 1000.));
        let (mut apps, mut reactor) = test_context();
        let space = SpaceId::new(1);
        apps.make_app_and_settle_on_screen(&mut reactor, screen, space, 1, make_windows(3));
        let dir = tempfile::tempdir().expect("a temp directory");
        let path = dir.path().join("mid-session.trace");
        let record = |path: Option<PathBuf>| Command::Reactor(ReactorCommand::RecordTrace { path });
        assert_eq!(reactor.handle_ipc_command(record(Some(path.clone()))), Ok(()));
        for command in [
            LayoutCommand::ToggleOrientation,
            LayoutCommand::ToggleOrientation,
        ] {
            assert_eq!(reactor.handle_ipc_command(Command::Layout(command)), Ok(()));
            apps.simulate_until_quiet(&mut reactor);
        }
        assert_eq!(reactor.handle_ipc_command(record(None)), Ok(()));

        let text = std::fs::read_to_string(&path).expect("the trace was written");
        let lines: Vec<&str> = text.lines().collect();
        for (at, prefix) in [(2, "Windows "), (3, "Transactions "), (4, "Inventory ")] {
            assert!(
                lines.get(at).is_some_and(|line| line.starts_with(prefix)),
                "header line {at} should be {prefix:?}"
            );
        }
        assert!(
            lines.iter().any(|line| line.starts_with("Out ")),
            "the frames written live are on the record"
        );

        let report = replay_trace(&path).expect("this build's trace replays");
        assert!(report.load_notes.is_empty(), "{:?}", report.load_notes);
        assert_eq!(report.skipped.keys().collect::<Vec<_>>(), [
            "command record_trace (the recording itself)"
        ]);
        assert_eq!(report.diverged, None, "{report:#?}");
        assert!(report.violations.is_empty(), "{:?}", report.violations);
        assert!(report.misses.is_empty(), "{:?}", report.misses);
        assert!(
            report
                .writes
                .iter()
                .filter(|write| write.ms > 0 || write.event_index > 8)
                .count()
                >= 3,
            "the toggles' writes are replayed: {:?}",
            report.writes
        );
        let tiled = report
            .final_windows
            .iter()
            .filter(|line| line.contains("tiled_on=[SpaceId(1)]"));
        assert_eq!(tiled.count(), 3, "{:#?}", report.final_windows);
    }
}

/// Golden trajectories over the same replay: `RIFT_TRACE_GOLDEN=record`,
/// `check` or `selftest` (see `harness/trace-golden/README.md`).
#[cfg(test)]
#[path = "replay_golden.rs"]
mod golden;
