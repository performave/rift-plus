//! The display record's saved form: what `layout.ron` keeps of a display
//! that is away, so that a restart of rift while it is away does not cost
//! its return (DC-01, DC-18).
//!
//! The record itself lives in the reactor (`actor::reactor::display_record`
//! and `display_archive`); this is plain data, the shape schema 6 gives the
//! file's `display_archive` field. Windows are kept by `WindowId`, which is
//! the app's process and the window-server id, and both outlast a restart of
//! rift for as long as the app runs; a window whose app quit meanwhile is not
//! found again, and the record lets it go as it would any window that closed.
//! Clocks are not kept: a timer the record was running starts over.

use serde::{Deserialize, Serialize};

use crate::actor::app::WindowId;
use crate::common::config::LayoutMode;
use crate::sys::screen::SpaceId;
use crate::sys::window_server::WindowServerId;

/// Everything the archive holds that a restart would otherwise lose.
#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default)]
pub struct SavedDisplayArchive {
    /// `displaced_windows = "spaces"`: the record standing, if one is.
    pub record: Option<SavedDisplayRecord>,
    /// Displays the record gave up waiting for, as recorded: their return is
    /// still a return (DC-18).
    pub given_up: Vec<SavedRecordedDisplay>,
    /// The last departure's layout, for `space restore-departure` (DC-53).
    pub last_departure: Option<SavedDepartureSnapshot>,
    /// `"float"` and `"tile"`: each departed display's archive, by uuid.
    pub entries: Vec<(String, SavedArchivedDisplay)>,
}

impl SavedDisplayArchive {
    pub fn is_empty(&self) -> bool {
        self.record.is_none()
            && self.given_up.is_empty()
            && self.last_departure.is_none()
            && self.entries.is_empty()
    }
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default)]
pub struct SavedRecordedDisplay {
    pub uuid: String,
    pub desktops: Vec<SpaceId>,
    pub shown: Option<SpaceId>,
}

/// `DisplayRecord`, less what only lasts an event or two: a pass in flight,
/// the windows rift had just sent, and its clocks.
#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default)]
pub struct SavedDisplayRecord {
    /// Every desktop's tree at departure, as a layout snapshot.
    pub layout: String,
    pub carried_layouts: Vec<(SpaceId, String)>,
    pub members: Vec<(SpaceId, Vec<WindowId>)>,
    pub modes: Vec<(SpaceId, Vec<LayoutMode>)>,
    pub windows: Vec<(WindowId, SpaceId)>,
    pub placed: Vec<(WindowId, SpaceId)>,
    pub displays: Vec<SavedRecordedDisplay>,
    pub survivor: String,
    pub seen: Vec<SpaceId>,
    pub met: Vec<SpaceId>,
    pub minted: Vec<SpaceId>,
    pub settled: bool,
    pub stopgaps: Vec<(SpaceId, SpaceId)>,
    pub user_commanded: Vec<SpaceId>,
    pub arrival: bool,
    /// Absent from archives written before desktop names were read.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub names: Vec<(SpaceId, crate::sys::screen::DesktopName)>,
}

#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default)]
pub struct SavedDepartureSnapshot {
    pub layout: String,
    pub then: Vec<(SpaceId, SpaceId)>,
}

/// A departed display's archive in the float and tile modes, less a return
/// trip in flight.
#[derive(Serialize, Deserialize, Clone, Debug, Default, PartialEq)]
#[serde(default)]
pub struct SavedArchivedDisplay {
    pub space: Option<SpaceId>,
    pub snapshot: String,
    pub windows: Vec<SavedExiledWindow>,
    pub settled: bool,
    pub parked_on: Option<SpaceId>,
    pub waiting_for: Option<String>,
    pub desktops: Vec<SpaceId>,
}

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq)]
pub struct SavedExiledWindow {
    pub wid: WindowId,
    pub wsid: Option<WindowServerId>,
    pub user_floating: Option<bool>,
    pub was_tiled: bool,
}
