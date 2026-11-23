//! The space commands that go through the scripting addition (SP-06 to
//! SP-13): switching to a desktop by its number, moving a window to one,
//! creating and destroying them. Upstream has no scripting addition and only
//! the gesture switch; these are the fork's, carried out by
//! `sys::space_switch` and `sys::scripting_addition`, and reported through the
//! IPC reply when they did nothing (IC-02).
//!
//! `space restore-departure` is not here: it is the display record's
//! (`display_record::restore_departure_layout`, DC-53).

use std::time::{Duration, Instant};

use tracing::{info, warn};

use super::{Changes, Reactor};
use crate::common::config::SpaceCommandTarget;
use crate::sys::screen::SpaceId;
use crate::sys::space_switch::{self, SpaceSwitch};
use crate::sys::{scripting_addition, window_server};

const SA_REQUIRED_CREATE: &str = "creating a space needs the scripting addition; run `sudo rift \
sa load` (`rift sa status` to check)";
const SA_REQUIRED_DESTROY: &str = "destroying a space needs the scripting addition; run `sudo \
rift sa load` (`rift sa status` to check)";
const SA_REQUIRED_MOVE: &str = "moving a window to a space needs the scripting addition; run \
`sudo rift sa load` (`rift sa status` to check)";

/// How long a desktop rift destroyed itself is kept from being remapped onto
/// the one its display lands on (SP-06).
const DESTROYED_ON_COMMAND: Duration = Duration::from_secs(10);

#[derive(Default)]
pub(super) struct SpaceCommands {
    /// The desktop `space destroy` destroyed, and when. From a snapshot a
    /// destroy looks exactly like macOS replacing a desktop, and the
    /// destroyed desktop's tree was carried onto the one the display landed
    /// on, swapping its tiles.
    destroyed_on_command: Option<(SpaceId, Instant)>,
}

impl Reactor {
    /// `space switch-to N`: the desktop numbered `index` across every
    /// display, in Mission Control order (SP-07), switched to on its own
    /// display (SP-13).
    pub(super) fn switch_to_space(&mut self, changes: &mut Changes, index: usize) {
        let switch = unsafe {
            space_switch::switch_to_space_index(index, self.config.settings.space_switch_method)
        };
        match switch {
            // Its display was showing it already, so nothing switched and no
            // space change will come to be followed (FO-03).
            SpaceSwitch::AlreadyShowing(space) => {
                self.arrive_on_already_shown_space(changes, space, None);
            }
            SpaceSwitch::Issued => {
                if let Some(space) = space_switch::space_at_index(index) {
                    self.note_switch_toward_sent_window(space, &switch);
                }
            }
            SpaceSwitch::Unavailable => {
                if space_switch::space_at_index(index).is_none() {
                    self.fail_command(format!("there is no macOS space {index}"));
                } else {
                    self.fail_command(format!(
                        "rift could not tell which display holds macOS space {index}, so it did \
                         not switch"
                    ));
                }
            }
        }
    }

    /// Moves the focused window to a macOS space by 1-based index, and with
    /// `follow` switches there too (SP-10).
    ///
    /// Goes through rift's scripting addition, because macOS 26 leaves no
    /// unprivileged way to do it -- see `sys::scripting_addition`.
    pub(super) fn move_focused_window_to_space(
        &mut self,
        changes: &mut Changes,
        index: usize,
        follow: bool,
    ) {
        let Some(space) = space_switch::space_at_index(index) else {
            self.fail_command(format!("there is no macOS space {index}"));
            return;
        };
        let Some(wid) = self.main_window().or_else(|| self.window_id_under_cursor()) else {
            self.fail_command("there is no focused window to move");
            return;
        };
        let Some(window_server_id) =
            self.state.windows.window(wid).and_then(|window| window.info.sys_id)
        else {
            self.fail_command("that window has no window-server id, so it cannot be moved");
            return;
        };
        if !scripting_addition::move_window_to_space(window_server_id.as_u32(), space.get()) {
            self.fail_command(SA_REQUIRED_MOVE);
            return;
        }
        self.note_window_sent_to_space(window_server_id);
        // Filed on the desktop it was sent to now, not when the window server
        // says so. The merged reactor takes a native move only from an
        // authoritative snapshot, and the window inventory the window's
        // order-out asks for lands first: it reads the window on the desktop
        // it left, asks for it to be sent back there, and that pending
        // transfer then holds it filed on the old desktop through every
        // snapshot after (focus-warps move-follow-same-display).
        self.reassign_window_to_authoritative_space(changes, wid, space, false);
        // And in that desktop's tree, dormant as it may be (a shown one the
        // reassignment has already joined). The snapshot that shows it can
        // come while refreshes are blocked -- the switch's own echo
        // invalidates the topology while the reactor is still taking in the
        // snapshot that reports it -- and then neither that snapshot's window
        // reconcile nor the identical one after it puts the window in: it was
        // filed there and in no tree, which arriving and `window focus` both
        // pass over (FO-04).
        if !self.is_space_active(space) {
            self.reconcile_window_membership(changes, wid, Some(space));
        }
        // Sent to a desktop nobody is looking at, it is what arriving there
        // should show (FO-04).
        if !self.space_state.screens.iter().any(|screen| screen.space == Some(space)) {
            self.focus_warps.sent_to_space.insert(space, wid);
        }
        if follow {
            let switch = unsafe {
                space_switch::switch_to_space_index(index, self.config.settings.space_switch_method)
            };
            // Following a window onto a display that was already showing the
            // space it went to switches nothing, so arriving is all there is
            // to do -- and the window just sent there is the one to arrive on.
            if let SpaceSwitch::AlreadyShowing(space) = switch {
                self.arrive_on_already_shown_space(changes, space, Some(wid));
                return;
            }
            self.note_switch_toward_sent_window(space, &switch);
        }
    }

    /// `space create`: a new desktop right after the one the command aims at,
    /// focused (SP-08, SP-09).
    pub(super) fn create_space(&mut self) {
        let anchor = self.space_command_target();
        let before = space_switch::spaces_on_display_of(anchor).unwrap_or_default();
        let Some(created) = scripting_addition::create_space_after(anchor) else {
            if scripting_addition::is_available() {
                self.fail_command("created a space but could not find it on the display");
            } else {
                self.fail_command(SA_REQUIRED_CREATE);
            }
            return;
        };
        self.note_space_made_by_rift(created, anchor);
        // Already in the right place when the anchor was the last one.
        if before.last() == Some(&anchor) {
            scripting_addition::focus_space(created.get());
            return;
        }
        if !scripting_addition::move_space_after_space(created.get(), anchor.get(), true) {
            warn!(?created, "Created the space but could not move it into place");
        }
    }

    /// `space destroy`: the desktop the command aims at (SP-08), never then
    /// read as a replacement of the one the display lands on (SP-06).
    pub(super) fn destroy_space(&mut self) {
        let target = self.space_command_target();
        if scripting_addition::destroy_space(target.get()) {
            self.space_commands.destroyed_on_command = Some((target, crate::sys::trace::now()));
        } else {
            self.fail_command(SA_REQUIRED_DESTROY);
        }
    }

    /// Whether a remap from `previous` is rift's own destroy rather than
    /// macOS replacing the desktop (SP-06). A guard on what the snapshot
    /// lists could not make this distinction -- during a churn macOS lists a
    /// real replacement a snapshot before it shows it -- and it cost the
    /// battery genuine remaps in three scenarios.
    pub(super) fn remap_is_own_destroy(&self, previous: SpaceId, landed: SpaceId) -> bool {
        let own = self.space_commands.destroyed_on_command.is_some_and(|(destroyed, at)| {
            destroyed == previous
                && crate::sys::trace::now().saturating_duration_since(at) < DESTROYED_ON_COMMAND
        });
        if own {
            info!(
                destroyed = previous.get(),
                landed = landed.get(),
                "Not remapping a desktop rift destroyed onto the one the display landed on"
            );
            crate::sys::trace::act("remap_skipped_destroyed", &(previous.get(), landed.get()));
        }
        own
    }

    /// The desktop `space create` and `space destroy` act on. The focused
    /// desktop is the one holding the window with focus, and switching the
    /// other display to an empty desktop does not move it: an empty desktop
    /// has no window that could take focus. The pointer is the signal that
    /// survives, so by default the commands go by it, and fall back to the
    /// focused desktop only when it is over no display rift knows.
    /// `settings.space_target` turns that off.
    fn space_command_target(&self) -> SpaceId {
        if self.config.settings.space_target == SpaceCommandTarget::Pointer
            && let Ok(point) = window_server::current_cursor_location()
            && let Some(space) = self.screen_for_point(point).and_then(|screen| screen.space)
        {
            return space;
        }
        space_switch::active_space()
    }
}
