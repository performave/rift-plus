//! What this build makes of every configuration under `harness/config-compat`.
//!
//! The upstream sync replaces the config module wholesale, and the one file this
//! fork must go on reading exactly as it does today is the developer's own
//! `config.toml`. The unit tests in `common::config` cannot pin that down
//! across the merge: they reach the parser through private functions the new
//! module does not have. This test drives only what both modules expose --
//! `Config::read`, `Config::validate`, the public fields and the serialised
//! `Config` -- so the same file compiles on either side of the merge and the
//! two recordings compare field by field.
//!
//! It does nothing unless `RIFT_CONFIG_COMPAT` says what to do:
//!
//! - `record` writes one dump per fixture under
//!   `harness/config-compat/baseline/<rift version>/offline/`;
//! - `check` compares fresh dumps with the newest baseline there and fails on
//!   any difference, naming the fixtures and the fields;
//! - `dump` writes fresh dumps to `RIFT_CONFIG_COMPAT_DIR`, for
//!   `harness/config-compat/run.py --check` to sort into regressions and
//!   changes to review.
//!
//! `RIFT_CONFIG_COMPAT_DIR` also overrides the directory `record` writes and
//! `check` reads.

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use rift_protocol::{LayoutCommand, MetricsCommand, ReactorCommand};
use rift_wm::actor::wm_controller::{ConfiguredLayoutCommand, WmCmd};
use rift_wm::common::config::Config;
use serde::de::DeserializeOwned;
use serde_json::{Map, Value, json};
use tracing::field::{Field, Visit};
use tracing::span::{Attributes, Id, Record};
use tracing::subscriber::Interest;
use tracing::{Event, Level, Metadata, Subscriber};

const MODE: &str = "RIFT_CONFIG_COMPAT";
const DIR: &str = "RIFT_CONFIG_COMPAT_DIR";

/// The version `rift --version` prints, which names the baseline directory.
const VERSION: &str = match option_env!("RIFT_VERSION") {
    Some(version) => version,
    None => env!("CARGO_PKG_VERSION"),
};

#[test]
fn config_compat() {
    let Ok(mode) = std::env::var(MODE) else {
        eprintln!("config_compat: skipped; set {MODE}=record, check or dump");
        return;
    };
    eprintln!("config_compat: rift {VERSION}, {mode}");
    let explicit = std::env::var_os(DIR).map(PathBuf::from);
    let dumps = dump_everything();
    match mode.as_str() {
        "record" => write_dumps(&explicit.unwrap_or_else(own_baseline), &dumps),
        "dump" => write_dumps(&explicit.expect("dump needs RIFT_CONFIG_COMPAT_DIR"), &dumps),
        "check" => check(&explicit.unwrap_or_else(newest_baseline), &dumps),
        other => panic!("{MODE}={other}: expected record, check or dump"),
    }
}

fn harness() -> PathBuf { Path::new(env!("CARGO_MANIFEST_DIR")).join("harness/config-compat") }

fn own_baseline() -> PathBuf { harness().join("baseline").join(VERSION).join("offline") }

/// The baseline with the highest version, which is the one `--check` judges
/// against unless told otherwise.
fn newest_baseline() -> PathBuf {
    let root = harness().join("baseline");
    let mut versions: Vec<String> = std::fs::read_dir(&root)
        .unwrap_or_else(|error| panic!("{}: {error}", root.display()))
        .filter_map(|entry| entry.ok())
        .filter(|entry| entry.path().join("offline").is_dir())
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .collect();
    versions.sort_by_key(|version| version_key(version));
    let newest = versions.pop().expect("no recorded baseline to check against");
    root.join(newest).join("offline")
}

/// `0.5.10-plus.9+a22e05e15ab2.dirty` orders by its numbers; the commit only
/// breaks ties, which is as much as a name can say about which came later.
fn version_key(version: &str) -> (Vec<u64>, String) {
    let release = version.split('+').next().unwrap_or(version);
    let numbers = release
        .split(|ch: char| !ch.is_ascii_digit())
        .filter_map(|part| part.parse().ok())
        .collect();
    (numbers, version.to_string())
}

// ---------------------------------------------------------------- dumping

/// Every fixture's dump, keyed by its path under `fixtures/` without the
/// extension, plus the build's own defaults and its command vocabulary.
fn dump_everything() -> BTreeMap<String, Value> {
    let root = harness().join("fixtures");
    let mut paths = Vec::new();
    collect_fixtures(&root, &mut paths);
    assert!(!paths.is_empty(), "no fixtures under {}", root.display());

    let name = format!("rift-config-compat-{}", std::process::id());
    let scratch = std::env::temp_dir().join(name);
    std::fs::create_dir_all(&scratch).unwrap();

    let mut full = BTreeMap::new();
    let mut bases = BTreeMap::new();
    for path in &paths {
        let id = fixture_id(&root, path);
        let (dump, base) = dump_fixture(path, &scratch);
        if let Some(base) = base {
            bases.insert(id.clone(), base);
        }
        full.insert(id, dump);
    }
    full.insert("builtin/default".to_string(), dump_builtin_default(&scratch));
    full.insert("builtin/commands".to_string(), commands());
    let _ = std::fs::remove_dir_all(&scratch);

    // A generated fixture changes one thing against a base, so it keeps only
    // what differs from that base as this same build reads it. A default that
    // moves then moves both sides alike and is reported once, by the base.
    let mut dumps = BTreeMap::new();
    for (id, dump) in &full {
        let compact = match bases.get(id) {
            Some(base) => against_base(dump, base, full.get(base)),
            None => dump.clone(),
        };
        dumps.insert(id.clone(), compact);
    }
    dumps
}

fn collect_fixtures(dir: &Path, out: &mut Vec<PathBuf>) {
    let mut entries: Vec<PathBuf> = std::fs::read_dir(dir)
        .unwrap_or_else(|error| panic!("{}: {error}", dir.display()))
        .map(|entry| entry.unwrap().path())
        .collect();
    entries.sort();
    for path in entries {
        if path.is_dir() {
            collect_fixtures(&path, out);
        } else if path.extension().is_some_and(|ext| ext == "toml") {
            out.push(path);
        }
    }
}

fn fixture_id(root: &Path, path: &Path) -> String {
    let relative = path.strip_prefix(root).unwrap().with_extension("");
    relative.to_string_lossy().replace('\\', "/")
}

/// The `# base: <id>` line in a generated fixture's header, if it has one.
fn base_of(text: &str) -> Option<String> {
    text.lines()
        .take_while(|line| line.starts_with('#'))
        .find_map(|line| line.strip_prefix("# base:"))
        .map(|base| base.trim().to_string())
}

fn dump_fixture(path: &Path, scratch: &Path) -> (Value, Option<String>) {
    let before = std::fs::read(path).unwrap();
    let text = String::from_utf8_lossy(&before).into_owned();
    let (result, events) = read_capturing(|| Config::read(path));
    let mut dump = Map::new();
    match result {
        Ok(Ok(config)) => {
            dump.insert("outcome".into(), json!("accepted"));
            describe(&config, scratch, &mut dump);
        }
        Ok(Err(error)) => {
            dump.insert("outcome".into(), json!("rejected"));
            dump.insert("error".into(), json!(format!("{error:#}")));
        }
        Err(panic) => {
            dump.insert("outcome".into(), json!("panicked"));
            dump.insert("error".into(), json!(panic));
        }
    }
    dump.insert("warnings".into(), Value::Array(events));
    // A reader that rewrites the file it was handed -- to heal it, say -- is
    // a change in behaviour even when everything it returns is the same.
    let untouched = std::fs::read(path).map(|after| after == before).unwrap_or(false);
    dump.insert("source_unchanged".into(), json!(untouched));
    dump.insert("source_keys".into(), source_keys(&text));
    (Value::Object(dump), base_of(&text))
}

fn dump_builtin_default(scratch: &Path) -> Value {
    let (result, events) = read_capturing(Config::default);
    let mut dump = Map::new();
    match result {
        Ok(config) => {
            dump.insert("outcome".into(), json!("accepted"));
            describe(&config, scratch, &mut dump);
        }
        Err(panic) => {
            dump.insert("outcome".into(), json!("panicked"));
            dump.insert("error".into(), json!(panic));
        }
    }
    dump.insert("warnings".into(), Value::Array(events));
    Value::Object(dump)
}

/// Everything an accepted config amounts to: the effective settings with
/// every default filled in, the bindings as parsed, what `validate` (the
/// gate on every reload and `config set`) says of it, and whether it
/// survives the two round trips the running rift puts it through.
fn describe(config: &Config, scratch: &Path, dump: &mut Map<String, Value>) {
    let mut issues = config.validate();
    issues.sort();
    dump.insert("validate".into(), json!(issues));
    dump.insert("effective".into(), effective(config));
    dump.insert("bindings".into(), Value::Array(bindings(config)));
    dump.insert("conflicts".into(), json!(conflicts(config)));
    dump.insert("json_round_trip".into(), json_round_trip(config));
    let saved = scratch.join("saved.toml");
    dump.insert("toml_round_trip".into(), toml_round_trip(config, &saved));
}

fn effective(config: &Config) -> Value {
    json!({
        "settings": to_json(&config.settings),
        "virtual_workspaces": to_json(&config.virtual_workspaces),
    })
}

fn to_json(value: &impl serde::Serialize) -> Value {
    serde_json::to_value(value)
        .unwrap_or_else(|error| json!(format!("<unserializable: {error}>")))
}

/// One row per binding, in a stable order. `parsed` is the hotkey's own
/// structure, which tells a left-hand modifier from a generic one, and
/// `variant` names the command enum that claimed the action -- several
/// spellings exist in more than one of them, and the first to accept wins.
fn bindings(config: &Config) -> Vec<Value> {
    let mut rows = Vec::new();
    for (hotkey, command) in &config.keys {
        rows.push(json!({
            "hotkey": hotkey.to_string(),
            "parsed": format!("{hotkey:?}"),
            "command": to_json(command),
            "variant": format!("{command:?}"),
        }));
    }
    rows.sort_by_key(|row: &Value| row.to_string());
    rows
}

/// Hotkeys more than one binding answers to, compared the way upstream's
/// parser compares them: by the specific left/right modifiers each generic
/// one stands for. Upstream rejects a config with any of these.
fn conflicts(config: &Config) -> Vec<String> {
    let mut claims: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for (hotkey, _) in &config.keys {
        for modifiers in hotkey.modifiers.expand_to_specific() {
            let slot = format!("{modifiers:?} {:?}", hotkey.key_code);
            claims.entry(slot).or_default().push(hotkey.to_string());
        }
    }
    let mut clashes = BTreeSet::new();
    for claimants in claims.values_mut().filter(|claimants| claimants.len() > 1) {
        claimants.sort();
        clashes.insert(claimants.join(", "));
    }
    clashes.into_iter().collect()
}

/// `rift execute config set` serialises the whole running config to JSON,
/// writes one value into it and deserialises the result, so a config that
/// does not survive this cannot take a single `config set`.
fn json_round_trip(config: &Config) -> Value {
    let first = match serde_json::to_value(config) {
        Ok(value) => value,
        Err(error) => return json!({ "serialize": error.to_string() }),
    };
    let back = match serde_json::from_value::<Config>(first.clone()) {
        Ok(back) => back,
        Err(error) => return json!({ "deserialize": error.to_string() }),
    };
    let second = to_json(&back);
    if first == second {
        json!("ok")
    } else {
        json!({ "changed": changed_paths(&first, &second) })
    }
}

/// The document `rift execute config save` writes -- this fork's `Config::save`
/// serialises these same fields with `toml::to_string_pretty`, keyed by each
/// binding as it was written -- read back the way the next start reads it.
/// The live harness checks the real command.
fn toml_round_trip(config: &Config, saved: &Path) -> Value {
    #[derive(serde::Serialize)]
    struct Saved<'a, S, C, V> {
        settings: &'a S,
        keys: BTreeMap<String, &'a C>,
        virtual_workspaces: &'a V,
        modifier_combinations: BTreeMap<String, String>,
    }

    let specs = written_specs(config);
    let mut keys = BTreeMap::new();
    for (index, (hotkey, command)) in config.keys.iter().enumerate() {
        let spec = specs.get(index).cloned().unwrap_or_else(|| hotkey.to_string());
        keys.insert(spec, command);
    }
    let document = Saved {
        settings: &config.settings,
        keys,
        virtual_workspaces: &config.virtual_workspaces,
        modifier_combinations: BTreeMap::new(),
    };
    let text = match toml::to_string_pretty(&document) {
        Ok(text) => text,
        Err(error) => return json!({ "serialize": error.to_string() }),
    };
    std::fs::write(saved, text).unwrap();
    let back = match Config::read(saved) {
        Ok(back) => back,
        Err(error) => return json!({ "reread": format!("{error:#}") }),
    };
    let mut changed = changed_paths(&effective(config), &effective(&back));
    if bindings(config) != bindings(&back) {
        changed.push("bindings".to_string());
    }
    if changed.is_empty() {
        json!("ok")
    } else {
        json!({ "changed": changed })
    }
}

/// Each binding's key as the config wrote it, after its modifier combination
/// expanded, in the order of `config.keys`. Both sides of the merge serialise
/// it, under different names: this fork's `key_specs`, upstream's default
/// binding mode in `binding_mode_specs`. Reading it from the serialised config
/// keeps this file free of either field.
fn written_specs(config: &Config) -> Vec<String> {
    let value = to_json(config);
    let specs = value.get("key_specs").or_else(|| value.pointer("/binding_mode_specs/0/1"));
    let rows = specs.and_then(Value::as_array).cloned().unwrap_or_default();
    let spec = |row: &Value| row.pointer("/0").and_then(Value::as_str).map(str::to_string);
    rows.iter().filter_map(spec).collect()
}

/// The variants of every enum a key binding can name, as each enum's own
/// deserialiser lists them, with what it says when handed the bare name, an
/// empty table and a string it cannot know -- which is enough to tell a unit
/// command from one that takes an argument, and what the argument is: the
/// last probe lists an enum argument's own variants.
fn commands() -> Value {
    json!({
        "outcome": "accepted",
        "wm": vocabulary::<WmCmd>(),
        "configured_layout": vocabulary::<ConfiguredLayoutCommand>(),
        "layout": vocabulary::<LayoutCommand>(),
        "reactor": vocabulary::<ReactorCommand>(),
        "metrics": vocabulary::<MetricsCommand>(),
    })
}

fn vocabulary<T: DeserializeOwned>() -> Value {
    let probe = "config-compat-no-such-command";
    let listed = match serde_json::from_value::<T>(json!(probe)) {
        Ok(_) => return json!({ "error": "accepted a command that does not exist" }),
        Err(error) => error.to_string(),
    };
    let mut shapes = Map::new();
    for name in listed.split('`').skip(1).step_by(2).filter(|name| *name != probe) {
        let (mut table, mut string) = (Map::new(), Map::new());
        table.insert(name.to_string(), json!({}));
        string.insert(name.to_string(), json!(probe));
        let shape = json!({
            "bare": probe_shape::<T>(json!(name)),
            "empty_table": probe_shape::<T>(Value::Object(table)),
            "unknown_string": probe_shape::<T>(Value::Object(string)),
        });
        shapes.insert(name.to_string(), shape);
    }
    Value::Object(shapes)
}

fn probe_shape<T: DeserializeOwned>(value: Value) -> String {
    match serde_json::from_value::<T>(value) {
        Ok(_) => "ok".to_string(),
        Err(error) => error.to_string(),
    }
}

/// The keys a fixture sets, as the TOML parser sees them -- the fields a
/// change in reading must be judged against.
fn source_keys(text: &str) -> Value {
    let Ok(document) = text.parse::<toml::Table>() else {
        return Value::Null;
    };
    let mut keys = Vec::new();
    walk_toml("", &toml::Value::Table(document), &mut keys);
    json!(keys)
}

fn walk_toml(prefix: &str, value: &toml::Value, out: &mut Vec<String>) {
    match value {
        toml::Value::Table(table) => {
            for (key, value) in table {
                walk_toml(&join_path(prefix, key), value, out);
            }
        }
        toml::Value::Array(items) if items.iter().any(toml::Value::is_table) => {
            for (index, item) in items.iter().enumerate() {
                walk_toml(&format!("{prefix}[{index}]"), item, out);
            }
        }
        _ => out.push(prefix.to_string()),
    }
}

/// Dotted paths, with a segment quoted when it is not a bare TOML key -- a
/// display UUID is, a hotkey such as `Alt + H` is not.
fn join_path(prefix: &str, key: &str) -> String {
    let bare = !key.is_empty()
        && key.chars().all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '-');
    let segment = if bare {
        key.to_string()
    } else {
        format!("{key:?}")
    };
    if prefix.is_empty() {
        segment
    } else {
        format!("{prefix}.{segment}")
    }
}

// ------------------------------------------------------------ comparison

fn flatten(prefix: &str, value: &Value, out: &mut BTreeMap<String, Value>) {
    match value {
        Value::Object(map) if !map.is_empty() => {
            for (key, value) in map {
                flatten(&join_path(prefix, key), value, out);
            }
        }
        _ => {
            out.insert(prefix.to_string(), value.clone());
        }
    }
}

fn changed_paths(before: &Value, after: &Value) -> Vec<String> {
    let (mut old, mut new) = (BTreeMap::new(), BTreeMap::new());
    flatten("", before, &mut old);
    flatten("", after, &mut new);
    let paths: BTreeSet<&String> = old.keys().chain(new.keys()).collect();
    let paths = paths.into_iter().filter(|path| old.get(*path) != new.get(*path));
    paths.cloned().collect()
}

fn against_base(dump: &Value, base: &str, base_dump: Option<&Value>) -> Value {
    let mut compact = dump.as_object().cloned().unwrap_or_default();
    compact.insert("base".into(), json!(base));
    let Some(effective) = compact.remove("effective") else {
        return Value::Object(compact);
    };
    let base_effective = base_dump.and_then(|base| base.get("effective"));
    let Some(base_effective) = base_effective else {
        // The base itself was not accepted: there is nothing to subtract.
        compact.insert("effective".into(), effective);
        return Value::Object(compact);
    };
    let (mut old, mut new) = (BTreeMap::new(), BTreeMap::new());
    flatten("", base_effective, &mut old);
    flatten("", &effective, &mut new);
    let mut delta = Map::new();
    for (path, value) in &new {
        if old.get(path) != Some(value) {
            delta.insert(path.clone(), value.clone());
        }
    }
    let absent: Vec<&String> = old.keys().filter(|path| !new.contains_key(*path)).collect();
    compact.insert("effective_delta".into(), Value::Object(delta));
    if !absent.is_empty() {
        compact.insert("effective_absent".into(), json!(absent));
    }
    Value::Object(compact)
}

fn write_dumps(dir: &Path, dumps: &BTreeMap<String, Value>) {
    if dir.exists() {
        std::fs::remove_dir_all(dir).unwrap();
    }
    for (id, dump) in dumps {
        let path = dir.join(format!("{id}.json"));
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let mut text = serde_json::to_string_pretty(dump).unwrap();
        text.push('\n');
        std::fs::write(&path, text).unwrap();
    }
    let count = dumps.len();
    eprintln!("config_compat: wrote {count} dumps to {}", dir.display());
}

fn read_dumps(dir: &Path) -> BTreeMap<String, Value> {
    let mut paths = Vec::new();
    collect_json(dir, &mut paths);
    let mut dumps = BTreeMap::new();
    for path in paths {
        let id = fixture_id(dir, &path);
        let text = std::fs::read_to_string(&path).unwrap();
        let dump = serde_json::from_str(&text)
            .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
        dumps.insert(id, dump);
    }
    dumps
}

fn collect_json(dir: &Path, out: &mut Vec<PathBuf>) {
    let entries = std::fs::read_dir(dir)
        .unwrap_or_else(|error| panic!("{}: {error}", dir.display()));
    for entry in entries {
        let path = entry.unwrap().path();
        if path.is_dir() {
            collect_json(&path, out);
        } else if path.extension().is_some_and(|ext| ext == "json") {
            out.push(path);
        }
    }
}

/// The raw comparison: every fixture whose dump differs, and the fields that
/// differ in it. `run.py --check` reads the same dumps and says which of
/// these are regressions.
fn check(dir: &Path, dumps: &BTreeMap<String, Value>) {
    let baseline = read_dumps(dir);
    let mut report = Vec::new();
    for id in baseline.keys().filter(|id| !dumps.contains_key(*id)) {
        report.push(format!("{id}: in the baseline, not in this run"));
    }
    for id in dumps.keys().filter(|id| !baseline.contains_key(*id)) {
        report.push(format!("{id}: new in this run, not in the baseline"));
    }
    for (id, old) in &baseline {
        let Some(new) = dumps.get(id) else { continue };
        if old == new {
            continue;
        }
        let (mut before, mut after) = (BTreeMap::new(), BTreeMap::new());
        flatten("", old, &mut before);
        flatten("", new, &mut after);
        for path in changed_paths(old, new).iter().take(12) {
            let was = before.get(path).map_or("(absent)".to_string(), Value::to_string);
            let now = after.get(path).map_or("(absent)".to_string(), Value::to_string);
            report.push(format!("{id}: {path}: {} -> {}", clip(&was), clip(&now)));
        }
    }
    let changed = report.len();
    assert!(
        report.is_empty(),
        "config_compat: {changed} difference(s) against {}\n{}\n\
         harness/config-compat/run.py --check says which are regressions",
        dir.display(),
        report.join("\n")
    );
    eprintln!("config_compat: {} dumps match {}", dumps.len(), dir.display());
}

fn clip(text: &str) -> String {
    let text = text.replace('\n', "\\n");
    if text.chars().count() <= 160 {
        return text;
    }
    let head: String = text.chars().take(157).collect();
    format!("{head}...")
}

// -------------------------------------------------------------- warnings

/// Runs `read`, catching both a panic and every warning it logs. The fork
/// drops a key it does not know and says so only in the log, so the log is
/// part of what a config reads as.
fn read_capturing<T>(read: impl FnOnce() -> T) -> (Result<T, String>, Vec<Value>) {
    let events = Arc::new(Mutex::new(Vec::new()));
    let dispatch = tracing::Dispatch::new(Capture(events.clone()));
    let guarded = || catch_unwind(AssertUnwindSafe(read));
    let result = tracing::dispatcher::with_default(&dispatch, guarded);
    let result = result.map_err(|panic| {
        let text = panic.downcast_ref::<String>().cloned();
        let text = text.or_else(|| panic.downcast_ref::<&str>().map(|text| text.to_string()));
        text.unwrap_or_else(|| "panic without a message".to_string())
    });
    let events = events.lock().unwrap().clone();
    (result, events)
}

struct Capture(Arc<Mutex<Vec<Value>>>);

impl Subscriber for Capture {
    fn register_callsite(&self, _: &'static Metadata<'static>) -> Interest { Interest::sometimes() }

    fn enabled(&self, metadata: &Metadata<'_>) -> bool { *metadata.level() <= Level::WARN }

    fn new_span(&self, _: &Attributes<'_>) -> Id { Id::from_u64(1) }

    fn record(&self, _: &Id, _: &Record<'_>) {}

    fn record_follows_from(&self, _: &Id, _: &Id) {}

    fn event(&self, event: &Event<'_>) {
        let mut fields = Fields::default();
        event.record(&mut fields);
        let metadata = event.metadata();
        self.0.lock().unwrap().push(json!({
            "level": metadata.level().to_string(),
            "target": metadata.target(),
            "message": fields.message,
            "fields": fields.rest,
        }));
    }

    fn enter(&self, _: &Id) {}

    fn exit(&self, _: &Id) {}
}

#[derive(Default)]
struct Fields {
    message: String,
    rest: BTreeMap<String, String>,
}

impl Visit for Fields {
    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        let value = format!("{value:?}");
        if field.name() == "message" {
            self.message = value;
        } else {
            self.rest.insert(field.name().to_string(), value);
        }
    }
}
