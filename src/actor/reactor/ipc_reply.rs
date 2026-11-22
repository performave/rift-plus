//! What the reply to a command sent over IPC says (IC-02).
//!
//! A command that did nothing says why and exits 1. Answering "Command
//! executed successfully" to a command that did nothing is the worst of the
//! failure modes: it sends you looking anywhere but at the cause. The reply
//! carries `dispatch`'s error for the command, or what `fail_command` noted
//! on a path that leaves it undone without returning one.

use super::*;

/// The layout commands rift drops while macOS is still changing the
/// displays: running them against a topology about to be replaced would
/// arrange windows for screens that are going away.
pub(super) const QUARANTINED: &str = "rift is waiting for macOS to finish changing the displays, \
so the command did nothing; try it again in a moment";

/// Under a float-by-default config the tile key is the only thing that ever
/// tiles a window, and a desktop handed back to macOS answering every press
/// with silence reads as "this app refuses to tile", not "this desktop is not
/// managed".
pub(super) const NOT_MANAGING_THIS_SPACE: &str = "rift is not managing this space, so the command \
did nothing; `rift execute space toggle-activated` hands it back";

impl Reactor {
    /// Runs one command from the CLI, and reports why it did nothing if it
    /// did nothing.
    pub(crate) fn handle_ipc_command(&mut self, command: Command) -> Result<(), String> {
        self.command_error = None;
        self.handle_loop_event(Event::Command(command));
        self.command_error.take().map_or(Ok(()), Err)
    }

    /// Records why the command in flight did nothing, on a path that leaves
    /// it undone without returning an error. The first reason given is the
    /// one the reply carries.
    pub(super) fn fail_command(&mut self, message: impl Into<String>) {
        let message = message.into();
        warn!("{message}");
        self.command_error.get_or_insert(message);
    }

    /// `dispatch`'s error for a command is what its reply says.
    pub(super) fn note_command_error(&mut self, error: &anyhow::Error) {
        self.command_error.get_or_insert_with(|| format!("{error:#}"));
    }
}

/// How long `save-and-exit` waits for its reply to leave before rift exits.
/// The reply is written as soon as the reactor returns from the command; this
/// is only a margin for the IPC thread to send it.
const EXIT_AFTER_REPLY: std::time::Duration = std::time::Duration::from_millis(250);

#[cfg(test)]
thread_local! {
    pub(super) static EXIT_REQUESTED: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

/// Exits rift once the command in flight has been answered. `save-and-exit`
/// used to exit inside the command, so its client never heard that the save
/// had worked and waited until it gave up. Under test the request is noted
/// instead: a test process cannot exit.
pub(super) fn exit_once_answered() {
    #[cfg(test)]
    {
        let _ = EXIT_AFTER_REPLY;
        EXIT_REQUESTED.with(|requested| requested.set(true));
    }
    #[cfg(not(test))]
    std::thread::spawn(|| {
        std::thread::sleep(EXIT_AFTER_REPLY);
        std::process::exit(0);
    });
}

/// Why a command the CLI and the hotkeys can send has nothing to run on in
/// this build, if it has nothing. The fork's commands parse and reach the
/// reactor, but some of what carries them out has not been ported onto the
/// merged reactor and layout engine yet; each answer names the sync port
/// that brings it back, which removes its arm here.
pub(super) fn not_ported(command: &Command) -> Option<&'static str> {
    Some(match command {
        // TODO(sync port 9): the display record.
        Command::Reactor(ReactorCommand::RestoreDepartureLayout) => {
            "restoring a desktop's departure layout needs the display record, which is not \
             ported yet (sync port 9), so it did nothing"
        }
        _ => return None,
    })
}
