//! Golden trajectories: what every recorded trace makes this build write,
//! kept as a baseline and compared against later builds.
//!
//! `RIFT_TRACE_GOLDEN=record` replays every trace under `tests/traces` and
//! `harness/trace-golden/traces` and writes, per trace, the frames written
//! (window as `pid:idx`, frame, replay time), the state trajectory, every
//! invariant verdict and the divergence point to
//! `harness/trace-golden/baseline/<rev>/<trace>.json`. `=check` replays them
//! again and fails with findings against the newest baseline; `=selftest`
//! proves the check fails when it should. Unset, the test does nothing, so
//! the harness's corpus costs an ordinary `cargo test` nothing.
//!
//! Replay is open-loop: the recorded apps and window server reacted to what
//! the recording build wrote, so after the first write that differs from the
//! live recording nothing later means anything. The divergence point is
//! therefore the primary signal. A write that changes before the baseline's
//! divergence point is a behaviour change and fails; one after it is
//! reported and does not.
//!
//! The trace header embeds the config and the layout engine as this fork
//! serializes them, and both change shape across an upstream merge. A trace
//! that does not load strictly is retried through a lenient loader (unknown
//! config keys dropped, missing ones defaulted, unreadable lines dropped),
//! and one that does not load at all is reported as such, never as a
//! divergence. See `harness/trace-golden/README.md`.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::{
    DESERIALIZE_THREAD_HANDLE, LegacyReader, ReplayReport, ReplayWrite, read_config,
    read_transactions_header, read_windows_header, replay_trace,
};
use crate::actor::app::AppThreadHandle;
use crate::actor::reactor::Event;
use crate::actor::{self};
use crate::common::config::Config;
use crate::layout_engine::LayoutEngine;
use crate::sys::trace::{OutLine, SysLine};

/// Bumped when a field of the report changes meaning, so a baseline is never
/// compared field by field with one it cannot be compared with.
const FORMAT: u32 = 1;
/// Replay is deterministic, so a frame more than half a pixel off is a
/// different write.
const FRAME_SLACK: f64 = 0.5;
const TRACE_DIRS: [&str; 2] = ["tests/traces", "harness/trace-golden/traces"];
const BASELINE_DIR: &str = "harness/trace-golden/baseline";
/// The differences from the baseline that are meant (`Accepted`).
const ACCEPTED_FILE: &str = "harness/trace-golden/accepted.toml";

/// One trace's replay, as the check compares it.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Golden {
    format: u32,
    trace: String,
    dir: String,
    bytes: u64,
    fnv64: String,
    rev: String,
    load: Load,
    /// How many lines the loader numbered: the `line` of everything below.
    lines: usize,
    /// Whether this module's reading of each line's time agreed with every
    /// write's. When it does not, positions are compared by time alone.
    lines_agree: bool,
    /// The lines of the replay's synthetic prelude (`ReplayReport::prelude`),
    /// whose writes are compared apart (`set_aside`). A baseline recorded
    /// before reports kept them has none, and is read with this run's.
    prelude: Vec<usize>,
    events: usize,
    live_writes: usize,
    request_kinds: BTreeMap<String, usize>,
    divergence: Option<Divergence>,
    writes: Vec<GoldenWrite>,
    violations: Vec<Verdict>,
    after_divergence: Vec<Verdict>,
    trajectory: Vec<Step>,
    misses: Vec<String>,
    drifts: usize,
    final_windows: Vec<String>,
    /// What the replay left out on purpose (`ReplayReport::skipped`): events
    /// and headers this build has no equivalent for, and commands that act
    /// outside the reactor.
    skipped: BTreeMap<String, usize>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Load {
    /// `strict`, `lenient` or `failed`.
    status: String,
    /// What the lenient loader changed to make the trace load.
    notes: Vec<String>,
    /// For `failed`: the part of the trace that did not load.
    stage: String,
    reason: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct GoldenWrite {
    ms: u64,
    line: usize,
    window: String,
    frame: [f64; 4],
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Divergence {
    ms: u64,
    line: usize,
    /// Index into `writes` of the first write made after the runs parted.
    write: usize,
    kind: String,
    text: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Verdict {
    ms: u64,
    line: usize,
    invariant: String,
    window: String,
    text: String,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Step {
    ms: u64,
    line: usize,
    text: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
struct Manifest {
    format: u32,
    rev: String,
    /// `git describe` of the tree that recorded it, whatever `rev` says.
    git_describe: String,
    version: String,
    recorded_at_unix: u64,
    traces: Vec<ManifestEntry>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default)]
struct ManifestEntry {
    trace: String,
    dir: String,
    fnv64: String,
    load: String,
    divergence_ms: Option<u64>,
}

struct TraceFile {
    path: PathBuf,
    /// The directory it was found in, relative to the repository.
    dir: String,
    name: String,
}

impl TraceFile {
    fn stem(&self) -> &str { self.name.strip_suffix(".trace").unwrap_or(&self.name) }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Severity {
    /// A behaviour change the replay can vouch for: before the divergence
    /// point, or a trace that no longer loads.
    Fail,
    /// Not a failure, but someone should look: the replay reproduces more of
    /// the recording than it did, or a violation went away.
    Review,
    /// After the divergence point, or bookkeeping.
    Note,
}

impl Severity {
    fn label(self) -> &'static str {
        match self {
            Severity::Fail => "FAIL",
            Severity::Review => "REVIEW",
            Severity::Note => "NOTE",
        }
    }
}

#[derive(Debug, Clone)]
struct Finding {
    severity: Severity,
    kind: &'static str,
    text: String,
}

fn finding(severity: Severity, kind: &'static str, text: String) -> Finding {
    Finding { severity, kind, text }
}

/// A difference from the baseline that is meant: a decision of the upstream
/// sync, or upstream behaviour it took, read from `ACCEPTED_FILE`. The writes
/// or steps it names are set aside before the comparison, on the side it
/// names, so whatever else differs still fails; an accepted divergence point
/// makes the trace trusted only up to where it now parts. Each one used is
/// reported for review with its reason; one that matched nothing is noted,
/// since a baseline recorded afresh makes it stale.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Accepted {
    /// The trace's name, without `.trace`.
    trace: String,
    /// `writes`, `trajectory` or `divergence`.
    what: String,
    /// For `writes` and `trajectory`, whose entries to set aside: `now` (what
    /// this build does that the baseline did not) or `baseline`.
    side: String,
    /// A regex, on a write as `pid:idx <- (x,y wxh)`, on a step's text, or on
    /// the divergence's text.
    matches: String,
    /// Only entries at these lines; any line when empty.
    lines: Vec<usize>,
    reason: String,
    /// The decision, port or commit the difference comes from.
    by: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct AcceptedFile {
    /// The baseline the differences are from (its `rev`). Checked against
    /// any other, as a baseline recorded afresh is, the file does nothing.
    baseline: String,
    accepted: Vec<Accepted>,
}

/// The accepted differences, or why the file does not read.
fn accepted_differences(root: &Path) -> Result<AcceptedFile, String> {
    let path = root.join(ACCEPTED_FILE);
    let Ok(text) = std::fs::read_to_string(&path) else {
        return Ok(AcceptedFile::default());
    };
    let file: AcceptedFile = toml::from_str(&text).map_err(|error| error.to_string())?;
    for entry in &file.accepted {
        let sides = ["now", "baseline"];
        let known = match entry.what.as_str() {
            "writes" | "trajectory" => sides.contains(&entry.side.as_str()),
            "divergence" => entry.side.is_empty() || entry.side == "now",
            _ => false,
        };
        if !known || entry.trace.is_empty() || entry.reason.is_empty() {
            return Err(format!(
                "{}: {entry:?} names no trace, kind, side or reason",
                ACCEPTED_FILE
            ));
        }
        Regex::new(&entry.matches).map_err(|error| format!("{}: {error}", entry.trace))?;
    }
    Ok(file)
}

/// Rewrites the reactor's `Debug` text into the identities the report uses:
/// `pid:idx` for a window, a bare number for a space, `(x,y wxh)` for a
/// frame. A later build is free to print its types differently; these do
/// not change.
struct Normalizer {
    window: Regex,
    space: Regex,
    rect: Regex,
    whole: Regex,
    line: Regex,
    ident: Regex,
}

impl Normalizer {
    fn new() -> Self {
        let n = r"(-?[0-9][0-9.e+-]*)";
        let point = format!(r"CGPoint \{{ x: {n}, y: {n} \}}");
        let size = format!(r"CGSize \{{ width: {n}, height: {n} \}}");
        let rect = format!(r"CGRect \{{ origin: {point}, size: {size} \}}");
        Normalizer {
            window: Regex::new(r"WindowId \{ pid: (-?\d+), idx: (\d+) \}").unwrap(),
            space: Regex::new(r"SpaceId\((\d+)\)").unwrap(),
            rect: Regex::new(&rect).unwrap(),
            whole: Regex::new(r"\b(\d+)\.0\b").unwrap(),
            line: Regex::new(r"^line (\d+)(?: @(\d+)ms)?: (.*)$").unwrap(),
            ident: Regex::new(r"\b(\d+:\d+)\b").unwrap(),
        }
    }

    fn text(&self, text: &str) -> String {
        let text = self.window.replace_all(text, "$1:$2");
        let text = self.space.replace_all(&text, "$1");
        let text = self.rect.replace_all(&text, "($1,$2 ${3}x$4)");
        self.whole.replace_all(&text, "$1").into_owned()
    }

    /// `line N[ @Mms]: rest` into its parts; a text without the prefix is
    /// all rest.
    fn split<'a>(&self, text: &'a str) -> (usize, Option<u64>, &'a str) {
        let Some(caps) = self.line.captures(text) else {
            return (0, None, text);
        };
        let line = caps[1].parse().unwrap_or(0);
        let ms = caps.get(2).and_then(|ms| ms.as_str().parse().ok());
        (line, ms, caps.get(3).map_or("", |rest| rest.as_str()))
    }

    fn window_in(&self, text: &str) -> String {
        self.ident.find(text).map(|m| m.as_str().to_string()).unwrap_or_default()
    }
}

/// Which of `replay_trace`'s five invariants a violation is about.
fn invariant(text: &str) -> &'static str {
    let any = |needles: &[&str]| needles.iter().any(|needle| text.contains(needle));
    if any(&["while the button was down", "while the user was dragging"]) {
        "1-write-during-drag"
    } else if any(&["wrote an empty frame"]) {
        "2-empty-frame"
    } else if any(&["is tiled on two spaces", "is floating and tiled"]) {
        "3-two-places"
    } else if any(&["from display"]) {
        "4-display-bounce"
    } else if any(&["moved floating window"]) {
        "5-float-moved"
    } else {
        "other"
    }
}

fn fnv64(bytes: &[u8]) -> String {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in bytes {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0100_0000_01b3);
    }
    format!("{hash:016x}")
}

/// The time of every line the loader numbers, read the way
/// `read_trace_with_handle` reads a trace: after the two header lines, each
/// `Ev`, `Sys` and `Out` line and each legacy RON event, skipping blank
/// lines, `Act` notes and the window-store and transaction headers.
fn line_times(text: &str) -> Vec<u64> {
    let skipped = ["Windows ", "Transactions ", "Inventory ", "Act "];
    let mut times = Vec::new();
    for line in text.lines().skip(2) {
        if line.trim().is_empty() || skipped.iter().any(|prefix| line.starts_with(prefix)) {
            continue;
        }
        let ms = match line.strip_prefix("Ev ") {
            Some(rest) => rest.split(' ').next().and_then(|ms| ms.parse().ok()),
            None => json_ms(line),
        };
        times.push(ms.unwrap_or(0));
    }
    times
}

fn json_ms(line: &str) -> Option<u64> {
    let start = line.find("\"ms\":")? + 5;
    let digits: String = line[start..].chars().take_while(char::is_ascii_digit).collect();
    digits.parse().ok()
}

fn frame_text(frame: &[f64; 4]) -> String {
    format!("({},{} {}x{})", frame[0], frame[1], frame[2], frame[3])
}

fn same_place(a: &GoldenWrite, b: &GoldenWrite) -> bool {
    let close = |(x, y): (&f64, &f64)| (x - y).abs() <= FRAME_SLACK;
    a.window == b.window && a.frame.iter().zip(b.frame.iter()).all(close)
}

fn same_write(a: &GoldenWrite, b: &GoldenWrite) -> bool { a.ms == b.ms && same_place(a, b) }

/// Fills in the report from one replay. `text` is the trace as the loader
/// read it, for the time of each line.
fn golden_from(golden: &mut Golden, text: &str, report: &ReplayReport, norm: &Normalizer) {
    let times = line_times(text);
    let at = |line: usize| times.get(line).copied().unwrap_or(0);
    // Within one event the writes go out in whatever order the reactor walks
    // its windows. That order is not behaviour, and a build walking them
    // differently has not changed; the order of the writes to any one window
    // is kept.
    let mut writes: Vec<&ReplayWrite> = report.writes.iter().collect();
    writes.sort_by_key(|write| (write.event_index, write.window));
    golden.lines = times.len();
    golden.lines_agree = writes.iter().all(|write| at(write.event_index) == write.ms);
    golden.prelude = report.prelude.clone();
    golden.events = report.events;
    golden.live_writes = report.live_writes.len();
    golden.request_kinds = report.request_kinds.clone();
    golden.divergence = report.diverged.as_deref().map(|text| divergence(text, &writes, norm));
    golden.writes = writes
        .iter()
        .map(|write| GoldenWrite {
            ms: write.ms,
            line: write.event_index,
            window: format!("{}:{}", write.window.pid, write.window.idx.get()),
            frame: [
                write.frame.origin.x,
                write.frame.origin.y,
                write.frame.size.width,
                write.frame.size.height,
            ],
        })
        .collect();
    let verdict = |text: &String| {
        let text = norm.text(text);
        let (line, _, rest) = norm.split(&text);
        Verdict {
            ms: at(line),
            line,
            invariant: invariant(rest).to_string(),
            window: norm.window_in(rest),
            text: rest.to_string(),
        }
    };
    golden.violations = report.violations.iter().map(verdict).collect();
    golden.after_divergence = report.after_divergence.iter().map(verdict).collect();
    let mut trajectory: Vec<Step> = report
        .state_changes
        .iter()
        .map(|change| {
            let change = norm.text(change);
            let (line, _, rest) = norm.split(&change);
            Step {
                ms: at(line),
                line,
                text: rest.to_string(),
            }
        })
        .collect();
    trajectory.sort_by(|a, b| (a.line, &a.text).cmp(&(b.line, &b.text)));
    golden.trajectory = trajectory;
    golden.misses = report.misses.iter().map(|miss| norm.text(miss)).collect();
    golden.drifts = report.drifts.len();
    let mut windows: Vec<String> = report.final_windows.iter().map(|w| norm.text(w)).collect();
    if windows.len() > 1 {
        windows[1..].sort();
    }
    golden.final_windows = windows;
    golden.skipped = report.skipped.clone();
}

/// Where the replay parted from the recording, from `ReplayReport::diverged`,
/// with the index of the first write made after it.
fn divergence(text: &str, writes: &[&ReplayWrite], norm: &Normalizer) -> Divergence {
    let (line, ms, rest) = norm.split(text);
    let kind = if rest.contains("replay wrote") {
        "replay-write-unmatched"
    } else if rest.contains("acknowledged a write") {
        "ack-unmatched"
    } else if rest.contains("and the replay did not") {
        "live-write-unreproduced"
    } else {
        "other"
    };
    let before = writes.iter().take_while(|write| write.event_index < line).count();
    // A replay write that matched nothing is itself one of the line's writes:
    // find which by the text `LiveWrites::on_replay_write` printed for it.
    let printed = |write: &ReplayWrite| {
        format!(
            "replay wrote ({},{} {}x{}) to {:?};",
            write.frame.origin.x,
            write.frame.origin.y,
            write.frame.size.width,
            write.frame.size.height,
            write.window
        )
    };
    let unmatched_write = kind == "replay-write-unmatched";
    let unmatched = writes
        .iter()
        .enumerate()
        .skip(before)
        .take_while(|(_, write)| write.event_index == line)
        .find(|(_, write)| unmatched_write && rest.starts_with(&printed(write)));
    Divergence {
        ms: ms.unwrap_or(0),
        line,
        write: unmatched.map_or(before, |(index, _)| index),
        kind: kind.to_string(),
        text: norm.text(rest),
    }
}

// ---------------------------------------------------------------- loading

/// `replay_trace`, with a panic in the loader or the reactor turned into an
/// error: a trace a later build cannot replay is a finding, not the end of
/// the check.
fn replay_guarded(path: &Path) -> Result<ReplayReport, (String, String)> {
    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| replay_trace(path)));
    match outcome {
        Ok(Ok(report)) => Ok(report),
        Ok(Err(error)) => Err(("load".to_string(), format!("{error:#}"))),
        Err(panic) => {
            let text = panic
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| panic.downcast_ref::<&str>().map(|text| text.to_string()))
                .unwrap_or_else(|| "a panic with no message".to_string());
            Err(("panic".to_string(), text))
        }
    }
}

fn failed(stage: &str, reason: String) -> Load {
    Load {
        status: "failed".to_string(),
        notes: Vec::new(),
        stage: stage.to_string(),
        reason,
    }
}

/// Why one line after the header did not read.
enum Unreadable {
    /// The replay can do without the line.
    Drop(&'static str, String),
    /// Nothing in the trace can be replayed.
    Fatal(String),
}

/// A trace this build cannot read strictly, made into one it can where that
/// is cheap and loses nothing the replay depends on, with notes saying what
/// was changed. `Ok(None)` when nothing needed changing.
///
/// - The config: keys this build does not know are dropped, keys it has and
///   the recording lacks get this build's defaults, and failing that one
///   recorded value at a time is replaced by its default.
/// - The window-store and transaction headers, when they no longer read, are
///   dropped: the replay then builds the window store from the synthetic
///   launch events and seeds transaction ids from the apps' echoes, the paths
///   a trace from before those headers takes.
/// - An `Ev`, `Sys` or `Out` line that no longer reads is dropped and
///   counted. The replay is faithful up to the first one, at most.
/// - The layout snapshot gets no leniency: it is not cheap, and a replay from
///   a substituted layout would compare nothing.
fn lenient(text: &str) -> Result<Option<(String, Vec<String>)>, Load> {
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() < 2 {
        let reason = "the trace has no config and layout lines".to_string();
        return Err(failed("header", reason));
    }
    let mut notes = Vec::new();
    let config = lenient_config(lines[0], &mut notes);
    let config = config.map_err(|reason| failed("config", reason))?;
    if let Err(error) = LayoutEngine::deserialize_snapshot_from_str(lines[1]) {
        return Err(failed("layout", format!("{error:#}")));
    }
    let (tx, _rx) = actor::channel();
    let handle = AppThreadHandle::new_for_test(tx);
    DESERIALIZE_THREAD_HANDLE.with(|slot| slot.borrow_mut().replace(handle));
    let first = config.unwrap_or_else(|| lines[0].to_string());
    let mut out = vec![first, lines[1].to_string()];
    let mut dropped: BTreeMap<&'static str, (usize, String)> = BTreeMap::new();
    for (number, line) in lines.iter().enumerate().skip(2) {
        match readable(line) {
            Ok(()) => out.push(line.to_string()),
            Err(Unreadable::Fatal(reason)) => return Err(failed("events", reason)),
            Err(Unreadable::Drop(kind, error)) => {
                let entry = dropped.entry(kind).or_insert((0, String::new()));
                if entry.0 == 0 {
                    entry.1 = format!("file line {}: {error}", number + 1);
                }
                entry.0 += 1;
            }
        }
    }
    for (kind, (count, first)) in &dropped {
        let note = format!("dropped {count} unreadable {kind} line(s) (first: {first})");
        notes.push(note);
    }
    if notes.is_empty() {
        return Ok(None);
    }
    Ok(Some((out.join("\n") + "\n", notes)))
}

fn readable(line: &str) -> Result<(), Unreadable> {
    if line.trim().is_empty() || line.starts_with("Act ") {
        return Ok(());
    }
    if line.starts_with("Flight ") {
        let reason = "a flight-recorder dump has no state header and is not a recording";
        return Err(Unreadable::Fatal(reason.to_string()));
    }
    let drop = |kind: &'static str| move |error: String| Unreadable::Drop(kind, error);
    // Read the way the replay reads them: the fork's window store, which the
    // merged one does not read, is a documented skip there, not damage.
    if let Some(rest) = line.strip_prefix("Windows ") {
        return read_windows_header(rest).map(|_| ()).map_err(drop("window-store header"));
    }
    if let Some(rest) = line.strip_prefix("Transactions ") {
        return read_transactions_header(rest).map(|_| ()).map_err(drop("transactions header"));
    }
    if let Some(rest) = line.strip_prefix("Inventory ") {
        return reads::<Value>(rest).map_err(drop("inventory header"));
    }
    if let Some(rest) = line.strip_prefix("Out ") {
        return reads::<OutLine>(rest).map_err(drop("Out"));
    }
    if let Some(rest) = line.strip_prefix("Sys ") {
        return reads::<SysLine>(rest).map_err(drop("Sys"));
    }
    if let Some(rest) = line.strip_prefix("Ev ") {
        let Some((ms, event)) = rest.split_once(' ') else {
            return Err(Unreadable::Drop("Ev", "no event after the time".to_string()));
        };
        if ms.parse::<u64>().is_err() {
            return Err(Unreadable::Drop("Ev", format!("time {ms:?}")));
        }
        return event_reads(event).map_err(drop("Ev"));
    }
    if let Some(rest) = line.strip_prefix("Sys") {
        let read = ron::de::from_str::<SysLine>(rest).map(|_| ());
        return read.map_err(|error| Unreadable::Drop("Sys", error.to_string()));
    }
    let read = ron::de::from_str::<Event>(line).map(|_| ());
    read.map_err(|error| Unreadable::Drop("legacy event", error.to_string()))
}

fn reads<T: serde::de::DeserializeOwned>(json: &str) -> Result<(), String> {
    serde_json::from_str::<T>(json).map(|_| ()).map_err(|error| error.to_string())
}

/// Whether an event reads any of the ways `read_trace_with_handle` tries:
/// as this build's, as one the fork recorded (`LegacyReader`, which maps it
/// or skips it on purpose), or as the oldest traces' RON.
fn event_reads(json: &str) -> Result<(), String> { LegacyReader::default().read(json).map(|_| ()) }

/// The config header made loadable, or `Ok(None)` when it loads as it is:
/// the reader's own mending (`read_config`), written back out for the
/// rewritten trace.
fn lenient_config(line: &str, notes: &mut Vec<String>) -> Result<Option<String>, String> {
    if serde_json::from_str::<Config>(line).is_ok() || ron::de::from_str::<Config>(line).is_ok() {
        return Ok(None);
    }
    let config = read_config(line, notes)?;
    serde_json::to_string(&config).map(Some).map_err(|error| error.to_string())
}

/// Replays one trace for the report: strictly first, exactly as
/// `recorded_traces_replay_cleanly` does, and through the lenient loader only
/// when that fails, so a trace this build reads is never rewritten.
fn run_one(file: &TraceFile, rev: &str, norm: &Normalizer) -> Golden {
    let bytes = std::fs::read(&file.path).unwrap_or_default();
    let mut golden = Golden {
        format: FORMAT,
        trace: file.name.clone(),
        dir: file.dir.clone(),
        bytes: bytes.len() as u64,
        fnv64: fnv64(&bytes),
        rev: rev.to_string(),
        ..Golden::default()
    };
    let text = String::from_utf8_lossy(&bytes).into_owned();
    let (stage, strict_error) = match replay_guarded(&file.path) {
        // The reader mends a config this build does not read as it is (every
        // trace recorded before the merge), and says what it changed.
        Ok(report) => {
            let status = if report.load_notes.is_empty() {
                "strict"
            } else {
                "lenient"
            };
            golden.load = Load {
                status: status.to_string(),
                notes: report.load_notes.clone(),
                ..Load::default()
            };
            golden_from(&mut golden, &text, &report, norm);
            return golden;
        }
        Err(error) => error,
    };
    let (rewritten, notes) = match lenient(&text) {
        Ok(Some(rewritten)) => rewritten,
        // Everything reads: what failed is the replay itself.
        Ok(None) => {
            golden.load = failed(&stage, strict_error);
            return golden;
        }
        Err(mut load) => {
            load.reason = format!("{}; strictly: {strict_error}", load.reason);
            golden.load = load;
            return golden;
        }
    };
    let temp = tempfile::NamedTempFile::new().and_then(|mut temp| {
        std::io::Write::write_all(&mut temp, rewritten.as_bytes())?;
        Ok(temp)
    });
    let temp = match temp {
        Ok(temp) => temp,
        Err(error) => {
            let reason = format!("could not write the rewritten trace: {error}");
            golden.load = failed("lenient", reason);
            return golden;
        }
    };
    match replay_guarded(temp.path()) {
        Ok(report) => {
            golden.load = Load {
                status: "lenient".to_string(),
                notes,
                ..Load::default()
            };
            golden_from(&mut golden, &rewritten, &report, norm);
        }
        Err((stage, error)) => {
            golden.load = failed(&stage, format!("{error}; strictly: {strict_error}"));
            golden.load.notes = notes;
        }
    }
    golden
}

// ------------------------------------------------------------ the report

fn one<T: Serialize>(value: &T) -> String { serde_json::to_string(value).unwrap_or_default() }

fn pretty<T: Serialize>(value: &T) -> String {
    let text = serde_json::to_string_pretty(value).unwrap_or_default();
    text.replace('\n', "\n  ")
}

fn rows<T: Serialize>(items: &[T]) -> String {
    if items.is_empty() {
        return "[]".to_string();
    }
    let rows: Vec<String> = items.iter().map(|item| format!("    {}", one(item))).collect();
    format!("[\n{}\n  ]", rows.join(",\n"))
}

/// The report as JSON with one write, verdict or step per line, so a
/// baseline reads and diffs by entry.
fn to_json(golden: &Golden) -> String {
    let fields = [
        ("format", one(&golden.format)),
        ("trace", one(&golden.trace)),
        ("dir", one(&golden.dir)),
        ("bytes", one(&golden.bytes)),
        ("fnv64", one(&golden.fnv64)),
        ("rev", one(&golden.rev)),
        ("load", pretty(&golden.load)),
        ("lines", one(&golden.lines)),
        ("lines_agree", one(&golden.lines_agree)),
        ("prelude", one(&golden.prelude)),
        ("events", one(&golden.events)),
        ("live_writes", one(&golden.live_writes)),
        ("request_kinds", one(&golden.request_kinds)),
        ("divergence", pretty(&golden.divergence)),
        ("writes", rows(&golden.writes)),
        ("violations", rows(&golden.violations)),
        ("after_divergence", rows(&golden.after_divergence)),
        ("trajectory", rows(&golden.trajectory)),
        ("misses", rows(&golden.misses)),
        ("drifts", one(&golden.drifts)),
        ("final_windows", rows(&golden.final_windows)),
        ("skipped", one(&golden.skipped)),
    ];
    let body: Vec<String> = fields.iter().map(|(key, json)| format!("  {key:?}: {json}")).collect();
    format!("{{\n{}\n}}\n", body.join(",\n"))
}

fn summary(golden: &Golden) -> String {
    if golden.load.status == "failed" {
        return format!("could not load {}: {}", golden.load.stage, golden.load.reason);
    }
    let writes = golden.writes.len();
    let divergence = match &golden.divergence {
        Some(d) => {
            let (ms, write, kind) = (d.ms, d.write, &d.kind);
            format!("diverges @{ms}ms at write {write} of {writes} ({kind})")
        }
        None => format!("{writes} writes, never diverges"),
    };
    let skipped: usize = golden.skipped.values().sum();
    format!(
        "{} load, {} events, {divergence}, {} violations ({} after), {} unanswered, {skipped} skipped",
        golden.load.status,
        golden.events,
        golden.violations.len(),
        golden.after_divergence.len(),
        golden.misses.len()
    )
}

// ------------------------------------------------------------ comparison

/// Everything about `now` that differs from `baseline`, weighted by where it
/// happened relative to the baseline's divergence point.
fn compare(baseline: &Golden, now: &Golden) -> Vec<Finding> { compare_with(baseline, now, &[]) }

/// `compare`, with the differences `accepted` names set aside first.
fn compare_with(baseline: &Golden, now: &Golden, accepted: &[&Accepted]) -> Vec<Finding> {
    let mut out = Vec::new();
    if now.load.status == "failed" {
        let what = match now.load.stage.as_str() {
            "config" | "layout" | "header" => format!("header: {}", now.load.stage),
            "panic" => "the replay, which panicked".to_string(),
            _ => "events".to_string(),
        };
        let text = format!("could not load {what}: {}", now.load.reason);
        out.push(finding(Severity::Fail, "load-failed", text));
        return out;
    }
    if baseline.load.status == "failed" {
        let reason = &baseline.load.reason;
        let text = format!("the baseline did not load either ({reason}): nothing to compare");
        out.push(finding(Severity::Review, "baseline-load-failed", text));
        return out;
    }
    if baseline.fnv64 != now.fnv64 {
        let (was, is) = (baseline.bytes, now.bytes);
        let text = format!("the trace changed since the baseline ({was} -> {is} bytes)");
        out.push(finding(Severity::Fail, "trace-changed", text));
        return out;
    }
    if now.load.notes != baseline.load.notes {
        let text = format!("{} load: {}", now.load.status, now.load.notes.join("; "));
        out.push(finding(Severity::Note, "header-leniency", text));
    }
    let by_line = baseline.lines == now.lines && baseline.lines_agree && now.lines_agree;
    if !by_line {
        let text = format!(
            "line numbering moved ({} -> {} lines, times agree {} -> {}): compared by time",
            baseline.lines, now.lines, baseline.lines_agree, now.lines_agree
        );
        out.push(finding(Severity::Note, "line-numbering", text));
    }
    let view = set_aside(baseline, now, accepted, &mut out);
    let (baseline, now) = (&view.baseline, &view.now);
    compare_writes(baseline, now, view.horizon, &mut out);
    let mut divergence = Vec::new();
    compare_divergence(baseline, now, &mut divergence);
    if let Some(entry) = view.divergence_accepted {
        let (reason, by) = (&entry.reason, &entry.by);
        let mut used = false;
        for f in divergence.iter_mut().filter(|f| f.severity == Severity::Fail) {
            let text = format!("{}: {}; {reason} [{by}]", f.kind, f.text);
            *f = finding(Severity::Review, "accepted", text);
            used = true;
        }
        if !used {
            let text = format!("divergence changed nothing to accept: {reason} [{by}]");
            out.push(finding(Severity::Note, "accepted-unused", text));
        }
    }
    out.extend(divergence);
    compare_verdicts(baseline, now, &mut out);
    compare_trajectory(baseline, now, by_line, view.trusted_to, &mut out);
    if baseline.final_windows != now.final_windows {
        let text = format!(
            "final state: baseline {:?}, now {:?}",
            baseline.final_windows, now.final_windows
        );
        // A replay that never parted from the recording vouches for its end
        // state too.
        if view.trusted_to.is_none() {
            out.push(finding(Severity::Fail, "final-state-changed", text));
        } else {
            out.push(finding(Severity::Note, "final-state-after-divergence", text));
        }
    }
    if baseline.misses != now.misses {
        let first = now.misses.first().map_or("none", |miss| miss.as_str());
        let (was, is) = (baseline.misses.len(), now.misses.len());
        let text = format!("unanswered questions {was} -> {is} (first now: {first})");
        out.push(finding(Severity::Note, "unanswered-questions", text));
    }
    if baseline.request_kinds != now.request_kinds {
        let text = format!("{:?} -> {:?}", baseline.request_kinds, now.request_kinds);
        out.push(finding(Severity::Note, "request-kinds", text));
    }
    if baseline.skipped != now.skipped {
        let text = format!("{:?} -> {:?}", baseline.skipped, now.skipped);
        out.push(finding(Severity::Note, "skipped-lines", text));
    }
    out
}

/// The two runs as the comparison sees them (`set_aside`).
struct View<'a> {
    baseline: Golden,
    now: Golden,
    /// How many of `baseline.writes` come before the point the comparison
    /// trusts the writes up to.
    horizon: usize,
    /// The (ms, line) the steps are trusted up to; `None` for all of them.
    trusted_to: Option<(u64, usize)>,
    /// The accepted difference that moved the divergence point, if one did.
    divergence_accepted: Option<&'a Accepted>,
}

/// A write as an accepted difference matches it: `pid:idx <- (x,y wxh)`.
fn write_text(write: &GoldenWrite) -> String {
    format!("{} <- {}", write.window, frame_text(&write.frame))
}

/// Keeps the writes `keep` says to, and the divergence point's index of the
/// first write past it pointing where it did. Returns how many went.
fn keep_writes(golden: &mut Golden, keep: impl Fn(&GoldenWrite) -> bool) -> usize {
    if let Some(d) = golden.divergence.as_mut() {
        d.write = golden.writes.iter().take(d.write).filter(|write| keep(write)).count();
    }
    let before = golden.writes.len();
    golden.writes.retain(|write| keep(write));
    before - golden.writes.len()
}

/// An accepted difference that set `count` writes or steps aside.
fn accepted_finding(entry: &Accepted, count: usize) -> Finding {
    let what = if entry.what == "writes" {
        "write(s)"
    } else {
        "step(s)"
    };
    let (side, reason, by) = (&entry.side, &entry.reason, &entry.by);
    let text = format!("{count} {what} of the {side} run set aside: {reason} [{by}]");
    finding(Severity::Review, "accepted", text)
}

/// The two runs with what is not to be compared set aside: the writes the
/// replay's prelude made, on both sides, then whatever `accepted` names.
///
/// The prelude rebuilds the state live was in when the recording began
/// (`ReplayReport::prelude`), and live made none of its writes. The replay
/// judges each against the header's store as it is made, and one that moves a
/// window parts the runs there, inside the prelude, which is a divergence
/// finding. Short of that, every write the prelude made put a window where it
/// already was: the replay rebuilding, not the trace's behaviour. Which
/// windows a build's prelude happens to write is not stable either
/// (0.5.10-plus.9's wrote them in five of nineteen traces), and it moved
/// every later write's position. They are compared apart, and only noted.
fn set_aside<'a>(
    baseline: &Golden,
    now: &Golden,
    accepted: &[&'a Accepted],
    out: &mut Vec<Finding>,
) -> View<'a> {
    let mut base = baseline.clone();
    let mut is = now.clone();
    let prelude = if now.prelude.is_empty() {
        &baseline.prelude
    } else {
        &now.prelude
    };
    let parted_in_prelude =
        |golden: &Golden| golden.divergence.as_ref().is_some_and(|d| prelude.contains(&d.line));
    if !prelude.is_empty() && !parted_in_prelude(baseline) && !parted_in_prelude(now) {
        let in_prelude = |write: &&GoldenWrite| prelude.contains(&write.line);
        let was: Vec<&GoldenWrite> = baseline.writes.iter().filter(in_prelude).collect();
        let are: Vec<&GoldenWrite> = now.writes.iter().filter(in_prelude).collect();
        let same = was.len() == are.len() && was.iter().zip(&are).all(|(a, b)| same_place(a, b));
        if !same {
            let text = format!(
                "the prelude wrote {} window(s), the baseline's {}: each where the header's \
                 store has it (the runs did not part there), and live wrote none of them; \
                 compared apart",
                are.len(),
                was.len()
            );
            out.push(finding(Severity::Note, "prelude-writes", text));
        }
        keep_writes(&mut base, |write| !prelude.contains(&write.line));
        keep_writes(&mut is, |write| !prelude.contains(&write.line));
    }
    let mut divergence_accepted = None;
    for entry in accepted {
        let Ok(pattern) = Regex::new(&entry.matches) else {
            continue;
        };
        let at = |line: usize| entry.lines.is_empty() || entry.lines.contains(&line);
        let golden = if entry.side == "baseline" {
            &mut base
        } else {
            &mut is
        };
        let count = match entry.what.as_str() {
            "writes" => keep_writes(golden, |w| !(at(w.line) && pattern.is_match(&write_text(w)))),
            "trajectory" => {
                let before = golden.trajectory.len();
                golden
                    .trajectory
                    .retain(|step| !(at(step.line) && pattern.is_match(&step.text)));
                before - golden.trajectory.len()
            }
            _ => {
                let matched = now
                    .divergence
                    .as_ref()
                    .is_some_and(|d| at(d.line) && pattern.is_match(&d.text));
                if matched {
                    divergence_accepted = Some(*entry);
                }
                usize::from(matched)
            }
        };
        if count == 0 {
            let text = format!("{} matched nothing: {} [{}]", entry.what, entry.reason, entry.by);
            out.push(finding(Severity::Note, "accepted-unused", text));
        } else if entry.what != "divergence" {
            out.push(accepted_finding(entry, count));
        }
    }
    let mut horizon = base.divergence.as_ref().map_or(usize::MAX, |d| d.write);
    let mut trusted_to = base.divergence.as_ref().map(|d| (d.ms, d.line));
    // An accepted earlier divergence point is where the trace stops being
    // trusted: past it the recording answers a run this build no longer
    // makes, the very difference accepted.
    if divergence_accepted.is_some()
        && let Some(d) = &is.divergence
        && trusted_to.is_none_or(|point| (d.ms, d.line) < point)
    {
        trusted_to = Some((d.ms, d.line));
        horizon = horizon.min(base.writes.iter().take_while(|w| w.line < d.line).count());
    }
    View {
        baseline: base,
        now: is,
        horizon,
        trusted_to,
        divergence_accepted,
    }
}

fn describe(write: Option<&GoldenWrite>) -> String {
    let Some(w) = write else {
        return "nothing".to_string();
    };
    let frame = frame_text(&w.frame);
    format!("@{}ms line {}: {} <- {frame}", w.ms, w.line, w.window)
}

/// `horizon`: how many of the baseline's writes come before its divergence
/// point, the ones a difference in fails.
fn compare_writes(baseline: &Golden, now: &Golden, horizon: usize, out: &mut Vec<Finding>) {
    let (a, b) = (&baseline.writes, &now.writes);
    let differs = a.iter().zip(b.iter()).position(|(x, y)| !same_write(x, y));
    let shorter = (a.len() != b.len()).then(|| a.len().min(b.len()));
    let Some(index) = differs.or(shorter) else {
        return;
    };
    let shared = match common_writes(a, b) {
        Some(common) => format!(
            "; in order, {common} of the baseline's {} writes are still made ({} gone, {} new)",
            a.len(),
            a.len() - common,
            b.len() - common
        ),
        None => String::new(),
    };
    let (was, is) = (describe(a.get(index)), describe(b.get(index)));
    let text = format!("write #{index}: baseline {was}, now {is}{shared}");
    if index < horizon {
        out.push(finding(Severity::Fail, "write-changed", text));
    } else {
        out.push(finding(Severity::Note, "write-changed-after-divergence", text));
    }
}

/// How many writes the two runs share in order (window and frame, at any
/// time), to tell one write added or dropped from everything after it
/// changing.
fn common_writes(a: &[GoldenWrite], b: &[GoldenWrite]) -> Option<usize> {
    if a.len().saturating_mul(b.len()) > 4_000_000 {
        return None;
    }
    let mut row = vec![0usize; b.len() + 1];
    for x in a {
        let mut diagonal = 0;
        for (j, y) in b.iter().enumerate() {
            let above = row[j + 1];
            row[j + 1] = if same_place(x, y) {
                diagonal + 1
            } else {
                above.max(row[j])
            };
            diagonal = above;
        }
    }
    Some(row[b.len()])
}

fn show_divergence(d: &Divergence) -> String {
    format!("@{}ms (line {}, write {}, {})", d.ms, d.line, d.write, d.kind)
}

fn compare_divergence(baseline: &Golden, now: &Golden, out: &mut Vec<Finding>) {
    let show = show_divergence;
    match (&baseline.divergence, &now.divergence) {
        (None, None) => {}
        (None, Some(is)) => {
            let text = format!(
                "now diverges {}: {}; the baseline reproduced the whole recording",
                show(is),
                is.text
            );
            out.push(finding(Severity::Fail, "divergence-new", text));
        }
        (Some(was), None) => {
            let text = format!("no longer diverges; the baseline did {}", show(was));
            out.push(finding(Severity::Review, "divergence-gone", text));
        }
        (Some(was), Some(is)) => {
            let text = format!("baseline {}, now {}: {}", show(was), show(is), is.text);
            if (is.ms, is.write) < (was.ms, was.write) {
                out.push(finding(Severity::Fail, "divergence-earlier", text));
            } else if (is.ms, is.write) > (was.ms, was.write) {
                out.push(finding(Severity::Review, "divergence-later", text));
            } else if is.kind != was.kind || is.text != was.text {
                out.push(finding(Severity::Note, "divergence-reworded", text));
            }
        }
    }
}

type VerdictKey = (String, String, u64);

fn count_verdicts(verdicts: &[Verdict]) -> BTreeMap<VerdictKey, (usize, String)> {
    let mut counts: BTreeMap<VerdictKey, (usize, String)> = BTreeMap::new();
    for verdict in verdicts {
        let key = (verdict.invariant.clone(), verdict.window.clone(), verdict.ms);
        counts.entry(key).or_insert((0, verdict.text.clone())).0 += 1;
    }
    counts
}

fn compare_verdicts(baseline: &Golden, now: &Golden, out: &mut Vec<Finding>) {
    let was = count_verdicts(&baseline.violations);
    let is = count_verdicts(&now.violations);
    for ((invariant, window, ms), (count, text)) in &is {
        let key = (invariant.clone(), window.clone(), *ms);
        if *count > was.get(&key).map_or(0, |(count, _)| *count) {
            let text = format!("@{ms}ms invariant {invariant} on {window}: {text}");
            out.push(finding(Severity::Fail, "violation-new", text));
        }
    }
    for ((invariant, window, ms), (count, text)) in &was {
        let key = (invariant.clone(), window.clone(), *ms);
        if *count > is.get(&key).map_or(0, |(count, _)| *count) {
            let text = format!("@{ms}ms invariant {invariant} on {window}: {text}");
            out.push(finding(Severity::Review, "violation-gone", text));
        }
    }
    if count_verdicts(&baseline.after_divergence) != count_verdicts(&now.after_divergence) {
        let (was, is) = (baseline.after_divergence.len(), now.after_divergence.len());
        let text = format!("{was} -> {is} violations after the divergence point");
        out.push(finding(Severity::Note, "after-divergence-verdicts", text));
    }
}

/// `trusted_to`: the (ms, line) the comparison trusts the steps up to, the
/// baseline's divergence point or an accepted earlier one; `None` for all.
fn compare_trajectory(
    baseline: &Golden,
    now: &Golden,
    by_line: bool,
    trusted_to: Option<(u64, usize)>,
    out: &mut Vec<Finding>,
) {
    let (a, b) = (&baseline.trajectory, &now.trajectory);
    let differs = a.iter().zip(b.iter()).position(|(x, y)| x.ms != y.ms || x.text != y.text);
    let shorter = (a.len() != b.len()).then(|| a.len().min(b.len()));
    let Some(index) = differs.or(shorter) else {
        return;
    };
    let (was, is) = (a.get(index), b.get(index));
    // Where the first difference is, on whichever side has an entry there.
    let first = [was, is].into_iter().flatten().min_by_key(|step| (step.ms, step.line));
    let trusted = first.is_some_and(|step| match trusted_to {
        None => true,
        Some((ms, line)) if by_line => (step.ms, step.line) < (ms, line),
        Some((ms, _)) => step.ms < ms,
    });
    let show = |step: Option<&Step>| match step {
        Some(s) => format!("@{}ms line {}: {}", s.ms, s.line, s.text),
        None => "nothing".to_string(),
    };
    let text = format!("state change #{index}: baseline {}, now {}", show(was), show(is));
    let (severity, kind) = match trusted {
        true => (Severity::Fail, "trajectory-changed"),
        false => (Severity::Note, "trajectory-changed-after-divergence"),
    };
    out.push(finding(severity, kind, text));
}

// ---------------------------------------------------------------- modes

fn corpus(root: &Path) -> Vec<TraceFile> {
    let only = std::env::var("RIFT_TRACE_GOLDEN_ONLY").unwrap_or_default();
    let filters: Vec<&str> = only.split(',').map(str::trim).filter(|f| !f.is_empty()).collect();
    let mut files = Vec::new();
    for dir in TRACE_DIRS {
        let Ok(entries) = std::fs::read_dir(root.join(dir)) else {
            continue;
        };
        for entry in entries.flatten() {
            let path = entry.path();
            if path.extension().and_then(|e| e.to_str()) != Some("trace") {
                continue;
            }
            let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
            if !filters.is_empty() && !filters.iter().any(|filter| name.contains(filter)) {
                continue;
            }
            let dir = dir.to_string();
            files.push(TraceFile { path, dir, name });
        }
    }
    files.sort_by(|a, b| a.name.cmp(&b.name));
    files
}

/// `git describe --tags --always --dirty` of the tree under test.
fn git_describe(root: &Path) -> Option<String> {
    let output = std::process::Command::new("git")
        .args(["describe", "--tags", "--always", "--dirty"])
        .current_dir(root)
        .output()
        .ok()?;
    let rev = String::from_utf8_lossy(&output.stdout).trim().to_string();
    (output.status.success() && !rev.is_empty()).then_some(rev)
}

/// What a baseline is named after: `RIFT_TRACE_GOLDEN_REV` when set (the
/// VM's `rift --version` string, so every harness's baseline for a build
/// carries one name), else `git describe`.
fn revision(root: &Path) -> String {
    let rev = std::env::var("RIFT_TRACE_GOLDEN_REV")
        .ok()
        .filter(|rev| !rev.is_empty())
        .or_else(|| git_describe(root))
        .unwrap_or_else(|| format!("unknown-{}", env!("CARGO_PKG_VERSION")));
    let safe = |c: char| c.is_ascii_alphanumeric() || "._+-".contains(c);
    rev.chars().map(|c| if safe(c) { c } else { '_' }).collect()
}

fn read_manifest(dir: &Path) -> Option<Manifest> {
    let text = std::fs::read_to_string(dir.join("MANIFEST.json")).ok()?;
    serde_json::from_str(&text).ok()
}

/// The baseline to check against: `RIFT_TRACE_GOLDEN_BASELINE` (a directory,
/// or a name under the baseline root), else the most recently recorded.
fn baseline_dir(root: &Path) -> Option<PathBuf> {
    if let Ok(named) = std::env::var("RIFT_TRACE_GOLDEN_BASELINE")
        && !named.is_empty()
    {
        let path = PathBuf::from(&named);
        if path.is_dir() {
            return Some(path);
        }
        return Some(root.join(BASELINE_DIR).join(named));
    }
    let mut best: Option<(u64, String, PathBuf)> = None;
    for entry in std::fs::read_dir(root.join(BASELINE_DIR)).ok()?.flatten() {
        let Some(manifest) = read_manifest(&entry.path()) else {
            continue;
        };
        let candidate = (manifest.recorded_at_unix, manifest.rev, entry.path());
        let newer = |best: &(u64, String, PathBuf)| (best.0, &best.1) < (candidate.0, &candidate.1);
        if best.as_ref().is_none_or(newer) {
            best = Some(candidate);
        }
    }
    best.map(|(_, _, path)| path)
}

fn record(files: &[TraceFile], root: &Path, rev: &str, norm: &Normalizer) -> Vec<String> {
    let dir = match std::env::var("RIFT_TRACE_GOLDEN_OUT") {
        Ok(out) if !out.is_empty() => PathBuf::from(out),
        _ => root.join(BASELINE_DIR).join(rev),
    };
    let mut names = std::collections::BTreeSet::new();
    let twice: Vec<String> = files
        .iter()
        .filter(|file| !names.insert(file.stem().to_string()))
        .map(|file| format!("two traces are named {}: rename one", file.name))
        .collect();
    if !twice.is_empty() {
        return twice;
    }
    std::fs::create_dir_all(&dir).expect("create the baseline directory");
    // A re-recording replaces the directory's reports, so a trace that has
    // since been removed does not linger in it.
    for entry in std::fs::read_dir(&dir).into_iter().flatten().flatten() {
        if entry.path().extension().and_then(|e| e.to_str()) == Some("json") {
            let _ = std::fs::remove_file(entry.path());
        }
    }
    let (count, shown) = (files.len(), dir.display());
    eprintln!("trace-golden record: {count} trace(s) -> {shown}");
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH);
    let mut manifest = Manifest {
        format: FORMAT,
        rev: rev.to_string(),
        git_describe: git_describe(root).unwrap_or_default(),
        version: env!("CARGO_PKG_VERSION").to_string(),
        recorded_at_unix: now.map_or(0, |elapsed| elapsed.as_secs()),
        traces: Vec::new(),
    };
    let mut problems = Vec::new();
    for file in files {
        let golden = run_one(file, rev, norm);
        eprintln!("  {:32} {}", file.name, summary(&golden));
        if golden.load.status == "failed" {
            problems.push(format!("{}: {}", file.name, summary(&golden)));
        }
        let path = dir.join(format!("{}.json", file.stem()));
        std::fs::write(&path, to_json(&golden)).expect("write a golden report");
        manifest.traces.push(ManifestEntry {
            trace: file.name.clone(),
            dir: file.dir.clone(),
            fnv64: golden.fnv64.clone(),
            load: golden.load.status.clone(),
            divergence_ms: golden.divergence.as_ref().map(|d| d.ms),
        });
    }
    let text = serde_json::to_string_pretty(&manifest).unwrap_or_default() + "\n";
    std::fs::write(dir.join("MANIFEST.json"), text).expect("write the manifest");
    problems
}

/// Replays `files` and compares each with its report in the baseline `dir`,
/// returning the findings by trace. With `whole_corpus`, a trace the baseline
/// has and the corpus no longer does is a finding too.
fn check_dir(
    files: &[TraceFile],
    dir: &Path,
    rev: &str,
    norm: &Normalizer,
    whole_corpus: bool,
    accepted: &[Accepted],
) -> Vec<(String, Finding)> {
    let mut out = Vec::new();
    let manifest = read_manifest(dir).unwrap_or_default();
    if manifest.format != FORMAT {
        let text = format!(
            "{} is format {} and this build writes {FORMAT}: record a new baseline",
            dir.display(),
            manifest.format
        );
        let f = finding(Severity::Fail, "baseline-format", text);
        out.push(("*".to_string(), f));
        return out;
    }
    for file in files {
        let path = dir.join(format!("{}.json", file.stem()));
        let baseline = read_report(&path);
        let now = run_one(file, rev, norm);
        let meant: Vec<&Accepted> =
            accepted.iter().filter(|entry| entry.trace == file.stem()).collect();
        let findings = match baseline {
            Ok(baseline) => compare_with(&baseline, &now, &meant),
            Err(error) => {
                let text = format!("no usable baseline report ({error}); now {}", summary(&now));
                vec![finding(Severity::Fail, "no-baseline", text)]
            }
        };
        if findings.iter().all(|f| f.severity != Severity::Fail) {
            eprintln!("  {:32} ok: {}", file.name, summary(&now));
        }
        out.extend(findings.into_iter().map(|f| (file.name.clone(), f)));
    }
    let missing = manifest
        .traces
        .iter()
        .filter(|entry| whole_corpus && !files.iter().any(|file| file.name == entry.trace));
    for entry in missing {
        let text = format!("in the baseline but not in {}: was it removed?", entry.dir);
        let f = finding(Severity::Fail, "trace-missing", text);
        out.push((entry.trace.clone(), f));
    }
    out
}

fn read_report(path: &Path) -> Result<Golden, String> {
    let text = std::fs::read_to_string(path).map_err(|error| error.to_string())?;
    serde_json::from_str::<Golden>(&text).map_err(|error| error.to_string())
}

fn print_findings(findings: &[(String, Finding)]) {
    let mut sorted: Vec<&(String, Finding)> = findings.iter().collect();
    sorted.sort_by_key(|(trace, f)| (f.severity, trace.clone()));
    for (trace, f) in sorted {
        eprintln!("{:6} {trace}: {}: {}", f.severity.label(), f.kind, f.text);
    }
    let count = |severity| findings.iter().filter(|(_, f)| f.severity == severity).count();
    eprintln!(
        "trace-golden: {} FAIL, {} REVIEW, {} NOTE",
        count(Severity::Fail),
        count(Severity::Review),
        count(Severity::Note)
    );
}

// -------------------------------------------------------------- selftest

/// A copy of `text` with the header lines and body replaced, replayed as a
/// trace of its own. Its hash is set to `base`'s so the comparison looks at
/// behaviour, not at the rewrite.
fn replay_rewritten(text: String, base: &Golden, rev: &str, norm: &Normalizer) -> Golden {
    let temp = tempfile::Builder::new().suffix(".trace").tempfile();
    let mut temp = temp.expect("a temp trace");
    let written = std::io::Write::write_all(&mut temp, text.as_bytes());
    written.expect("write the temp trace");
    let trace = TraceFile {
        path: temp.path().to_path_buf(),
        dir: "selftest".to_string(),
        name: base.trace.clone(),
    };
    let mut golden = run_one(&trace, rev, norm);
    golden.fnv64 = base.fnv64.clone();
    golden
}

fn file_size(path: &Path) -> u64 { std::fs::metadata(path).map_or(u64::MAX, |m| m.len()) }

/// The last write before the divergence point that is the trace's own, not
/// the prelude's: one whose change the check must fail.
fn last_trusted_write(golden: &Golden) -> Option<usize> {
    let horizon = golden.divergence.as_ref().map_or(golden.writes.len(), |d| d.write);
    golden.writes[..horizon]
        .iter()
        .rposition(|write| !golden.prelude.contains(&write.line))
}

fn has(findings: &[Finding], severity: Severity, kind: &str) -> bool {
    findings.iter().any(|f| f.severity == severity && f.kind == kind)
}

fn fails(findings: &[Finding]) -> bool { findings.iter().any(|f| f.severity == Severity::Fail) }

fn kinds(findings: &[Finding]) -> String {
    let kinds: Vec<String> =
        findings.iter().map(|f| format!("{} {}", f.severity.label(), f.kind)).collect();
    kinds.join(", ")
}

/// Proves the check fails when it should, on real replays: a write mutated
/// before the divergence point fails and one after it does not, a divergence
/// point that moves earlier fails, a header that does not load is reported
/// as that and not as a divergence, and a header the lenient loader can mend
/// replays exactly as the original. Returns the expectations that were not
/// met.
fn selftest(files: &[TraceFile], rev: &str, norm: &Normalizer) -> Vec<String> {
    let mut log: Vec<(bool, String)> = Vec::new();
    let mut expect = |ok: bool, what: &str, findings: &[Finding]| {
        let what = format!("{what} [{}]", kinds(findings));
        eprintln!("  {} {what}", if ok { "ok  " } else { "MISS" });
        log.push((ok, what));
    };
    // The smallest trace with a write before its divergence point, so there
    // is a trusted write to mutate, and the smallest that also has one after
    // it, for the checks about the divergence point itself.
    let mut by_size: Vec<&TraceFile> = files.iter().collect();
    by_size.sort_by_key(|file| file_size(&file.path));
    let mut chosen = None;
    let mut diverging = None;
    for file in by_size {
        if chosen.is_some() && diverging.is_some() {
            break;
        }
        let golden = run_one(file, rev, norm);
        let horizon = golden.divergence.as_ref().map_or(golden.writes.len(), |d| d.write);
        // Lenient is as good as strict here: since the merge every recorded
        // trace's config is mended.
        let Some(trusted) = last_trusted_write(&golden).filter(|_| golden.load.status != "failed")
        else {
            continue;
        };
        if diverging.is_none() && horizon < golden.writes.len() {
            diverging = Some((file.name.clone(), golden.clone(), horizon));
        }
        if chosen.is_none() {
            chosen = Some((file, golden, trusted));
        }
    }
    let Some((file, base, trusted)) = chosen else {
        let why = "no trace has a write before its divergence point to change";
        return vec![why.to_string()];
    };
    eprintln!("trace-golden selftest on {}: {}", file.name, summary(&base));

    let again = run_one(file, rev, norm);
    let findings = compare(&base, &again);
    let ok = findings.is_empty();
    expect(ok, "a second replay matches the first", &findings);

    let mut mutated = base.clone();
    mutated.writes[trusted].frame[2] += 37.0;
    let findings = compare(&mutated, &base);
    let ok = has(&findings, Severity::Fail, "write-changed");
    expect(ok, "a trusted write, changed, fails", &findings);

    // The prelude's writes are compared apart, and only those.
    let prelude_write = base.writes.iter().position(|w| base.prelude.contains(&w.line));
    match prelude_write {
        Some(index) => {
            let mut moved = base.clone();
            moved.writes[index].frame[0] += 37.0;
            let findings = compare(&moved, &base);
            let ok = has(&findings, Severity::Note, "prelude-writes") && !fails(&findings);
            expect(ok, "a write the prelude made, changed, is only noted", &findings);
            let mut parted = base.clone();
            parted.divergence = Some(Divergence {
                line: base.writes[index].line,
                write: index + 1,
                kind: "replay-write-unmatched".to_string(),
                ..Divergence::default()
            });
            moved.divergence = parted.divergence.clone();
            let findings = compare(&moved, &parted);
            let ok = has(&findings, Severity::Fail, "write-changed");
            expect(ok, "it fails once a run parts inside the prelude", &findings);
        }
        None => expect(false, "a trace whose prelude writes a window", &[]),
    }

    // An accepted difference is for review, and sets aside only what it
    // names: the changed write accepted passes, another write accepted does
    // not hide it.
    let changed = write_text(&base.writes[trusted]);
    let accept = |matches: String| Accepted {
        trace: base.trace.clone(),
        what: "writes".to_string(),
        side: "baseline".to_string(),
        matches,
        reason: "selftest".to_string(),
        ..Accepted::default()
    };
    let named = accept(format!(
        "^{}$",
        regex::escape(&write_text(&mutated.writes[trusted]))
    ));
    let mut also = accept(format!("^{}$", regex::escape(&changed)));
    also.side = "now".to_string();
    let findings = compare_with(&mutated, &base, &[&named, &also]);
    let ok = has(&findings, Severity::Review, "accepted") && !fails(&findings);
    expect(
        ok,
        "a changed write accepted on both sides is for review",
        &findings,
    );
    let other = accept("^no-such-window <- ".to_string());
    let findings = compare_with(&mutated, &base, &[&other]);
    let ok = has(&findings, Severity::Fail, "write-changed")
        && has(&findings, Severity::Note, "accepted-unused");
    expect(
        ok,
        "an accepted difference that matches nothing hides nothing",
        &findings,
    );

    match &diverging {
        Some((name, diverged, horizon)) => {
            eprintln!("trace-golden selftest on {name}: {}", summary(diverged));
            let mut mutated = diverged.clone();
            mutated.writes[*horizon].frame[0] += 37.0;
            let findings = compare(&mutated, diverged);
            let noted = has(&findings, Severity::Note, "write-changed-after-divergence");
            let ok = noted && !fails(&findings);
            expect(ok, "a write after it, changed, is noted", &findings);
            let mut later = diverged.clone();
            if let Some(d) = later.divergence.as_mut() {
                d.ms += 1000;
                d.write += 1;
            }
            let findings = compare(&later, diverged);
            let ok = has(&findings, Severity::Fail, "divergence-earlier");
            expect(ok, "a divergence point moved earlier fails", &findings);
            let findings = compare(diverged, &later);
            let ok = has(&findings, Severity::Review, "divergence-later") && !fails(&findings);
            expect(ok, "one moved later is for review", &findings);
            let mut gone = diverged.clone();
            gone.divergence = None;
            let findings = compare(&gone, diverged);
            let ok = has(&findings, Severity::Fail, "divergence-new");
            expect(ok, "a divergence where there was none fails", &findings);
        }
        None => expect(false, "a trace diverging with writes on both sides of it", &[]),
    }

    let mut violated = base.clone();
    violated.violations.push(Verdict {
        ms: 0,
        line: 0,
        invariant: "2-empty-frame".to_string(),
        window: "1:1".to_string(),
        text: "wrote an empty frame (0,0 0x0) to 1:1".to_string(),
    });
    let findings = compare(&base, &violated);
    let ok = has(&findings, Severity::Fail, "violation-new");
    expect(ok, "a new violation fails", &findings);

    let mut changed = base.clone();
    changed.fnv64 = "0".repeat(16);
    let findings = compare(&changed, &base);
    let ok = has(&findings, Severity::Fail, "trace-changed");
    expect(ok, "a trace changed under its baseline fails", &findings);

    let text = std::fs::read_to_string(&file.path).unwrap_or_default();
    let (config, rest) = text.split_once('\n').unwrap_or((text.as_str(), ""));
    let (layout, body) = rest.split_once('\n').unwrap_or((rest, ""));

    // A config from a build that knew a key this one does not, and lacked
    // one this one has: the lenient loader must make it replay exactly as
    // the original.
    let mut value: Value = serde_json::from_str(config).unwrap_or_default();
    let defaults = serde_json::to_value(Config::default()).unwrap_or_default();
    let removable = value["settings"].as_object().and_then(|settings| {
        let default_valued = |(key, item): &(&String, &Value)| {
            !item.is_object() && defaults["settings"].get(key.as_str()) == Some(*item)
        };
        settings.iter().find(default_valued).map(|(key, _)| key.clone())
    });
    match (removable, value["settings"].as_object_mut()) {
        (Some(key), Some(settings)) => {
            settings.remove(&key);
            settings.insert("golden_selftest_unknown".to_string(), Value::Bool(true));
            let golden = replay_rewritten(format!("{value}\n{layout}\n{body}"), &base, rev, norm);
            let notes = golden.load.notes.join("; ");
            let findings = compare(&base, &golden);
            let ok = golden.load.status == "lenient"
                && notes.contains("golden_selftest_unknown")
                && notes.contains(&key)
                && !fails(&findings);
            let what = format!("a config with an unknown key and no `{key}` replays the same");
            expect(ok, &what, &findings);
        }
        _ => expect(false, "a default-valued setting to drop from the config", &[]),
    }

    // A key binding to a command this build does not have: hotkeys are not
    // replayed, so replacing the bindings with the defaults must change
    // nothing.
    let mut value: Value = serde_json::from_str(config).unwrap_or_default();
    let missing = serde_json::json!({ "golden_selftest_no_such_command": 1 });
    if let Some(command) = value["key_specs"].get_mut(0).and_then(|spec| spec.get_mut(1)) {
        *command = missing.clone();
    }
    let binding = value["keys"].get_mut(0).and_then(|binding| binding.get_mut(1));
    if let Some(command) = binding {
        *command = missing;
        let golden = replay_rewritten(format!("{value}\n{layout}\n{body}"), &base, rev, norm);
        let notes = golden.load.notes.join("; ");
        let findings = compare(&base, &golden);
        let ok = golden.load.status == "lenient" && notes.contains("keys") && !fails(&findings);
        expect(ok, "a binding to a missing command replays the same", &findings);
    }

    // A window-store header this build cannot read is dropped, and the trace
    // still replays.
    let windows = body.lines().find(|line| line.starts_with("Windows "));
    if let Some(windows) = windows {
        let body = body.replacen(windows, "Windows [1,2,3]", 1);
        let golden = replay_rewritten(format!("{config}\n{layout}\n{body}"), &base, rev, norm);
        let notes = golden.load.notes.join("; ");
        let ok = golden.load.status == "lenient" && notes.contains("window-store header");
        expect(ok, "a window-store header that does not read is dropped", &[]);
    }

    let golden = replay_rewritten(format!("{config}\n(not a layout\n{body}"), &base, rev, norm);
    let findings = compare(&base, &golden);
    let header = findings.iter().any(|f| f.text.starts_with("could not load header: layout"));
    let only_that = findings.iter().all(|f| f.kind == "load-failed");
    let ok = golden.load.stage == "layout" && header && only_that;
    expect(ok, "an unloadable layout header is only that", &findings);

    let golden = replay_rewritten(format!("not a config\n{layout}\n{body}"), &base, rev, norm);
    let findings = compare(&base, &golden);
    let ok = golden.load.status == "failed" && golden.load.stage == "config";
    expect(ok, "a config header that does not load says so", &findings);

    if let Some(at) = body.rfind("\nEv ").map(|at| at + 1) {
        let end = body[at..].find('\n').map_or(body.len(), |end| at + end);
        let ms = body[at..end].split(' ').nth(1).unwrap_or("0");
        let event = format!("Ev {ms} {{\"GoldenSelftestNoSuchEvent\":null}}");
        let body = format!("{}{event}{}", &body[..at], &body[end..]);
        let golden = replay_rewritten(format!("{config}\n{layout}\n{body}"), &base, rev, norm);
        let noted = golden.load.notes.iter().any(|note| note.contains("dropped 1 unreadable Ev"));
        let ok = golden.load.status == "lenient" && noted;
        expect(ok, "an event this build cannot read is dropped and counted", &[]);
    }

    let back = serde_json::from_str::<Golden>(&to_json(&base));
    let ok = back.is_ok_and(|back| back == base);
    expect(ok, "a report survives its own JSON", &[]);

    // The whole check path, on disk: a baseline directory holding this
    // trace's report passes, and fails once one trusted write in it is
    // changed.
    let dir = tempfile::tempdir().expect("a temp baseline");
    let entry = ManifestEntry {
        trace: file.name.clone(),
        ..ManifestEntry::default()
    };
    let manifest = Manifest {
        format: FORMAT,
        rev: rev.to_string(),
        traces: vec![entry],
        ..Manifest::default()
    };
    let manifest = serde_json::to_string(&manifest).unwrap_or_default();
    let written = std::fs::write(dir.path().join("MANIFEST.json"), manifest);
    written.expect("write the manifest");
    let report = dir.path().join(format!("{}.json", file.stem()));
    let single = [TraceFile {
        path: file.path.clone(),
        dir: file.dir.clone(),
        name: file.name.clone(),
    }];
    std::fs::write(&report, to_json(&base)).expect("write the report");
    let clean: Vec<Finding> = check_dir(&single, dir.path(), rev, norm, true, &[])
        .into_iter()
        .map(|(_, f)| f)
        .collect();
    expect(!fails(&clean), "check against its own baseline passes", &clean);
    let mut mutated = base.clone();
    mutated.writes[trusted].window = "1:1".to_string();
    std::fs::write(&report, to_json(&mutated)).expect("write the report");
    let dirty: Vec<Finding> = check_dir(&single, dir.path(), rev, norm, true, &[])
        .into_iter()
        .map(|(_, f)| f)
        .collect();
    let ok = has(&dirty, Severity::Fail, "write-changed");
    expect(ok, "check against one changed trusted write fails", &dirty);

    log.into_iter().filter(|(ok, _)| !ok).map(|(_, what)| what).collect()
}

/// `RIFT_TRACE_GOLDEN=record|check|selftest`; see the module comment and
/// `harness/trace-golden/README.md`.
#[test]
fn golden_trajectories() {
    let Ok(mode) = std::env::var("RIFT_TRACE_GOLDEN") else {
        return;
    };
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let rev = revision(root);
    let files = corpus(root);
    let norm = Normalizer::new();
    let version = env!("CARGO_PKG_VERSION");
    let count = files.len();
    eprintln!("trace-golden {mode}: rift-wm {version} as {rev}, {count} traces");
    match mode.as_str() {
        "record" => {
            let problems = record(&files, root, &rev, &norm);
            assert!(problems.is_empty(), "\n{}", problems.join("\n"));
        }
        "check" => {
            let Some(dir) = baseline_dir(root) else {
                panic!("no baseline under {BASELINE_DIR}: record one first");
            };
            let whole = std::env::var("RIFT_TRACE_GOLDEN_ONLY").unwrap_or_default().is_empty();
            eprintln!("trace-golden check against {}", dir.display());
            let against = read_manifest(&dir).unwrap_or_default().rev;
            let (accepted, note) = match accepted_differences(root) {
                Ok(file) if file.baseline == against => (file.accepted, None),
                Ok(file) if file.accepted.is_empty() => (Vec::new(), None),
                Ok(file) => {
                    let (count, theirs) = (file.accepted.len(), file.baseline);
                    let text = format!(
                        "{ACCEPTED_FILE}'s {count} difference(s) are from baseline {theirs}, \
                         not {against}: not applied"
                    );
                    (
                        Vec::new(),
                        Some(finding(Severity::Note, "accepted-other-baseline", text)),
                    )
                }
                Err(error) => (
                    Vec::new(),
                    Some(finding(Severity::Fail, "accepted-unreadable", error)),
                ),
            };
            let mut findings = check_dir(&files, &dir, &rev, &norm, whole, &accepted);
            findings.extend(note.map(|f| ("*".to_string(), f)));
            print_findings(&findings);
            let fails = findings.iter().filter(|(_, f)| f.severity == Severity::Fail).count();
            assert!(fails == 0, "{fails} finding(s) to look at, above");
        }
        "selftest" => {
            let missed = selftest(&files, &rev, &norm);
            let missed = missed.join("\n");
            assert!(missed.is_empty(), "passed where it should fail:\n{missed}");
        }
        other => panic!("RIFT_TRACE_GOLDEN={other}: expected record, check or selftest"),
    }
}
