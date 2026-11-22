#!/usr/bin/env python3
"""config-compat: how this build reads configuration, and what changed since.

    run.py --baseline              record baseline/<rift version>/ from this checkout
    run.py --check [--against DIR] dump this build and classify every difference
    run.py --selftest              prove --check catches each kind of regression
    run.py --live-baseline         run live.py in the guest under the VM lock, record live.json
    run.py --live-check            run it again and compare with the newest live.json

The offline half drives tests/config_compat.rs, which reads every fixture under
fixtures/ through the fork's public `Config::read` and writes one dump each:
the outcome, the effective config with every default filled in (or, for a
generated fixture, only what it changed against its base), the bindings as
parsed, what `validate` says, the warnings logged while reading, and whether
the config survives the JSON round trip behind `config set` and the TOML one
behind `config save`. --check sorts the differences into regressions and
changes to review, and exits 1 on any regression.

The live half is live.py, which runs in the guest: hot reload, `config
set/get/save/reload`, and a broken file during hot reload, against the one
real rift there. See README.md.
"""
import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FIXTURES = HERE / "fixtures"
BASELINES = HERE / "baseline"
DOCUMENTED = HERE / "documented.json"
UPSTREAM_REF = "v0.8.6"

LIVE_BEGIN = "===CONFIG-COMPAT-LIVE-BEGIN==="
LIVE_END = "===CONFIG-COMPAT-LIVE-END==="

REGRESSION = "REGRESSION"
REVIEW = "REVIEW"


# ------------------------------------------------------------------- cargo

def run_test(mode, directory=None, quiet=False):
    """Run the dump test; returns (exit status, rift version it was built as, output)."""
    env = dict(os.environ, RIFT_CONFIG_COMPAT=mode)
    if directory is not None:
        env["RIFT_CONFIG_COMPAT_DIR"] = str(directory)
    command = ["cargo", "test", "--locked", "--test", "config_compat", "--", "--nocapture"]
    for attempt in range(4):
        proc = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True)
        output = proc.stdout + proc.stderr
        # The target directory is shared with every other harness, and
        # build.rs bakes CARGO_MANIFEST_DIR in at compile time: a harness
        # that builds an exported copy of the tree leaves a build script
        # behind that looks for the osax sources in a directory since
        # deleted. It is rebuilt for this checkout by the next build that
        # notices, so wait for one rather than report a failure that is not
        # this build's.
        if "failed to run custom build command" not in output or attempt == 3:
            break
        print("config-compat: the shared build script is another checkout's; waiting to retry",
              file=sys.stderr)
        time.sleep(30)
    match = re.search(r"config_compat: rift ([^\s,]+)", output)
    version = match.group(1) if match else None
    if proc.returncode != 0 and not quiet:
        sys.stderr.write(output[-6000:])
    return proc.returncode, version, output


def load_dumps(directory):
    dumps = {}
    for path in sorted(Path(directory).rglob("*.json")):
        dumps[str(path.relative_to(directory))[:-5]] = json.loads(path.read_text())
    return dumps


def version_key(version):
    release = version.split("+")[0]
    return ([int(n) for n in re.findall(r"\d+", release)], version)


def newest(kind):
    """The newest baseline directory holding `kind` (offline/ or live.json)."""
    if not BASELINES.exists():
        return None
    candidates = [p for p in BASELINES.iterdir() if (p / kind).exists()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: version_key(p.name))


# ----------------------------------------------------------------- fixtures

def fixture_meta():
    """The header of every fixture: what it exercises and what was expected."""
    meta = {}
    for path in sorted(FIXTURES.rglob("*.toml")):
        fid = str(path.relative_to(FIXTURES))[:-5]
        entry = {"notes": []}
        for line in path.read_text(errors="replace").splitlines():
            if not line.startswith("#"):
                break
            body = line[1:].strip()
            if ": " not in body:
                continue
            name, value = body.split(": ", 1)
            if name == "note":
                entry["notes"].append(value)
            elif name in ("id", "group", "key", "case", "expect", "base", "finding", "finding-check"):
                entry.setdefault(name, value)
        entry.setdefault("group", fid.split("/")[0] if not fid.startswith("generated/") else fid.split("/")[1])
        meta[fid] = entry
    return meta


def reading(dump):
    """accepted, invalid (parses, fails validate), dropped (keys cut), or rejected."""
    outcome = dump.get("outcome")
    if outcome != "accepted":
        return outcome
    if any("Ignored config keys" in w.get("message", "") for w in dump.get("warnings", [])):
        return "dropped"
    if dump.get("validate"):
        return "invalid"
    return "accepted"


def dropped_keys(dump):
    keys = []
    for warning in dump.get("warnings", []):
        if "Ignored config keys" in warning.get("message", ""):
            try:
                keys.extend(json.loads(warning.get("fields", {}).get("keys", "[]")))
            except json.JSONDecodeError:
                keys.append(warning.get("fields", {}).get("keys"))
    return keys


def last_line(text):
    lines = [line for line in (text or "").splitlines() if line.strip()]
    return lines[-1].strip() if lines else ""


def flatten(prefix, value, out):
    if isinstance(value, dict) and value:
        for key, item in value.items():
            bare = bool(re.fullmatch(r"[A-Za-z0-9_-]+", key))
            segment = key if bare else json.dumps(key)
            flatten(f"{prefix}.{segment}" if prefix else segment, item, out)
    else:
        out[prefix] = value
    return out


def show(value, limit=90):
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 3] + "..."


# ---------------------------------------------------------------- findings

class Findings:
    def __init__(self, documented):
        self.items = []
        self.documented = documented

    def add(self, severity, kind, fixture, what, old=None, new=None, path=None):
        if severity == REGRESSION and path is not None:
            reason = self.excused(fixture, path, old, new)
            if reason:
                severity, kind = REVIEW, f"{kind} (documented: {reason})"
        self.items.append(dict(severity=severity, kind=kind, fixture=fixture, what=what,
                               old=old, new=new, path=path))

    def excused(self, fixture, path, old, new):
        for entry in self.documented:
            if entry.get("path") != path:
                continue
            if not any(fnmatch.fnmatch(fixture, pattern) for pattern in entry.get("fixtures", ["*"])):
                continue
            if "old" in entry and entry["old"] != old:
                continue
            if "new" in entry and entry["new"] != new:
                continue
            return entry.get("why", "listed in documented.json")
        return None

    def regressions(self):
        return [item for item in self.items if item["severity"] == REGRESSION]

    def print(self, limit_per_group=6):
        groups = {}
        for item in self.items:
            label = (item["severity"], item["kind"], item["what"], show(item["old"]), show(item["new"]))
            groups.setdefault(label, []).append(item["fixture"])
        order = sorted(groups.items(), key=lambda kv: (kv[0][0] != REGRESSION, kv[0][1], kv[0][2]))
        for (severity, kind, what, old, new), fixtures in order:
            change = ""
            if old != "null" or new != "null":
                change = f": {old} -> {new}"
            where = ", ".join(fixtures[:limit_per_group])
            if len(fixtures) > limit_per_group:
                where += f", and {len(fixtures) - limit_per_group} more"
            print(f"{severity:10} {kind}: {what}{change}")
            print(f"{'':10} in {len(fixtures)} fixture(s): {where}")


def describe_fixture(fid, meta):
    entry = meta.get(fid, {})
    group = entry.get("group", "")
    key = entry.get("key", "")
    if fid.startswith("dev/"):
        return f"the developer's {fid.split('/')[1]} config"
    if group == "hotkey" and key.startswith("keys."):
        return f"hotkey {key[5:]!r}"
    if group == "action":
        return f"action form {fid.split('/')[-1]}"
    if key:
        return key
    return fid


def compare_commands(old, new, findings):
    for enum in sorted(set(old) | set(new)):
        if enum == "outcome":
            continue
        before, after = old.get(enum) or {}, new.get(enum) or {}
        if not isinstance(before, dict) or not isinstance(after, dict):
            continue
        for name in sorted(set(before) - set(after)):
            findings.add(REGRESSION, "action variant missing", "builtin/commands", f"{enum}::{name}",
                         path=f"commands.{enum}.{name}")
        for name in sorted(set(after) - set(before)):
            findings.add(REVIEW, "new action variant", "builtin/commands", f"{enum}::{name}")
        for name in sorted(set(before) & set(after)):
            if before[name] != after[name]:
                findings.add(REVIEW, "action argument shape changed", "builtin/commands",
                             f"{enum}::{name}", before[name], after[name])


def compare_values(fid, old, new, findings, set_by_fixture, anchor):
    """Leaf by leaf. An anchor compares whole effective configs; a based
    fixture compares only what it changed against its base."""
    before, after = flatten("", old or {}, {}), flatten("", new or {}, {})
    for path in sorted(set(before) | set(after)):
        if before.get(path, "<absent>") == after.get(path, "<absent>"):
            continue
        if path not in after:
            if anchor:
                findings.add(REGRESSION, "key gone from the effective config", fid, path, before[path], None,
                             path=path)
            else:
                findings.add(REGRESSION, "setting no longer takes effect", fid, path, before[path], None,
                             path=path)
        elif path not in before:
            if anchor:
                findings.add(REVIEW, "new key in the effective config", fid, path, None, after[path])
            else:
                findings.add(REVIEW, "fixture now also changes", fid, path, None, after[path])
        else:
            if anchor and not any(path == key or path.startswith(key + ".") for key in set_by_fixture):
                kind = "default changed"
            else:
                kind = "value read differently"
            findings.add(REGRESSION, kind, fid, path, before[path], after[path], path=path)


def binding_rows(dump):
    return {(row["hotkey"], json.dumps(row["command"], sort_keys=True)): row for row in dump.get("bindings", [])}


def compare_accepted(fid, old, new, meta, findings):
    anchor = "effective" in old or "effective" in new
    set_by_fixture = {key.split("[")[0] for key in (old.get("source_keys") or [])}
    if anchor:
        compare_values(fid, old.get("effective"), new.get("effective"), findings, set_by_fixture, True)
    else:
        compare_values(fid, old.get("effective_delta"), new.get("effective_delta"), findings, set_by_fixture,
                       False)

    issues_before, issues_after = set(old.get("validate") or []), set(new.get("validate") or [])
    added, removed = issues_after - issues_before, issues_before - issues_after
    if added and not removed:
        for issue in sorted(added):
            findings.add(REGRESSION, "newly fails validate (every reload and config set refused)", fid, issue)
    elif removed and not added:
        for issue in sorted(removed):
            findings.add(REVIEW, "no longer flagged by validate", fid, issue)
    elif added:
        findings.add(REVIEW, "validate message changed", fid, describe_fixture(fid, meta),
                     sorted(removed), sorted(added))

    lost = sorted(set(dropped_keys(new)) - set(dropped_keys(old)))
    kept = sorted(set(dropped_keys(old)) - set(dropped_keys(new)))
    for key in lost:
        findings.add(REGRESSION, "key now dropped as unknown", fid, key, path=f"dropped.{key}")
    for key in kept:
        findings.add(REVIEW, "key no longer dropped", fid, key)
    other_old = [w for w in old.get("warnings", []) if "Ignored config keys" not in w.get("message", "")]
    other_new = [w for w in new.get("warnings", []) if "Ignored config keys" not in w.get("message", "")]
    if other_old != other_new:
        findings.add(REVIEW, "warnings changed", fid, describe_fixture(fid, meta),
                     [w.get("message") for w in other_old], [w.get("message") for w in other_new])

    rows_before, rows_after = binding_rows(old), binding_rows(new)
    by_hotkey_after = {}
    for hotkey, command in rows_after:
        by_hotkey_after.setdefault(hotkey, []).append(command)
    for (hotkey, command), row in sorted(rows_before.items()):
        if (hotkey, command) in rows_after:
            if rows_after[(hotkey, command)]["parsed"] != row["parsed"]:
                findings.add(REGRESSION, "hotkey parses differently", fid, hotkey, row["parsed"],
                             rows_after[(hotkey, command)]["parsed"], path=f"bindings.{hotkey}")
            elif rows_after[(hotkey, command)]["variant"] != row["variant"]:
                findings.add(REVIEW, "action claimed by a different command enum", fid, hotkey, row["variant"],
                             rows_after[(hotkey, command)]["variant"])
        elif hotkey in by_hotkey_after:
            findings.add(REGRESSION, "binding reads differently", fid, hotkey, json.loads(command),
                         [json.loads(c) for c in by_hotkey_after[hotkey]], path=f"bindings.{hotkey}")
        else:
            findings.add(REGRESSION, "binding lost", fid, hotkey, json.loads(command), None,
                         path=f"bindings.{hotkey}")
    hotkeys_before = {hotkey for hotkey, _ in rows_before}
    for hotkey, command in sorted(rows_after):
        if (hotkey, command) not in rows_before and hotkey not in hotkeys_before:
            findings.add(REVIEW, "new binding", fid, hotkey, None, json.loads(command))

    if (old.get("conflicts") or []) != (new.get("conflicts") or []):
        findings.add(REVIEW, "hotkey conflicts changed", fid, describe_fixture(fid, meta),
                     old.get("conflicts"), new.get("conflicts"))
    for trip, consequence in [("json_round_trip", "config set would fail"),
                              ("toml_round_trip", "config save would not read back")]:
        before, after = old.get(trip), new.get(trip)
        if before == after:
            continue
        if before == "ok":
            findings.add(REGRESSION, f"{trip} broke ({consequence})", fid, describe_fixture(fid, meta),
                         before, after, path=trip)
        else:
            findings.add(REVIEW, f"{trip} changed", fid, describe_fixture(fid, meta), before, after)


def classify(baseline, current, meta, documented):
    findings = Findings(documented)
    for fid in sorted(set(baseline) - set(current)):
        findings.add(REGRESSION, "fixture missing from this run", fid, fid)
    for fid in sorted(set(current) - set(baseline)):
        findings.add(REVIEW, "new fixture with no baseline", fid, fid)
    for fid in sorted(set(baseline) & set(current)):
        old, new = baseline[fid], current[fid]
        if old == new:
            continue
        if fid == "builtin/commands":
            compare_commands(old, new, findings)
            continue
        group = meta.get(fid, {}).get("group", "")
        what = describe_fixture(fid, meta)
        was, now = old.get("outcome"), new.get("outcome")
        if was == "accepted" and now != "accepted":
            kind = "newly rejected"
            if fid.startswith("dev/"):
                kind = "THE DEVELOPER'S CONFIG IS NOW REJECTED (rift would start on the defaults)"
            elif group == "hotkey":
                kind = "hotkey newly unparsable"
            elif group == "action":
                kind = "action form no longer parses"
            findings.add(REGRESSION, kind, fid, what, None, last_line(new.get("error")),
                         path=meta.get(fid, {}).get("key", fid))
            continue
        if was != "accepted" and now == "accepted":
            findings.add(REVIEW, "now accepted", fid, what, last_line(old.get("error")), None)
            continue
        if was != "accepted":
            if old.get("error") != new.get("error"):
                findings.add(REVIEW, "error message changed", fid, what, last_line(old.get("error")),
                             last_line(new.get("error")))
            if old.get("source_unchanged") and not new.get("source_unchanged"):
                findings.add(REGRESSION, "reading the file rewrote it", fid, what)
            continue
        compare_accepted(fid, old, new, meta, findings)
        if old.get("source_unchanged") and not new.get("source_unchanged"):
            findings.add(REGRESSION, "reading the file rewrote it", fid, what)
        if old.get("source_keys") != new.get("source_keys"):
            findings.add(REVIEW, "TOML parser reads the keys differently", fid, what)
        if old.get("base") != new.get("base"):
            findings.add(REVIEW, "fixture base changed", fid, what, old.get("base"), new.get("base"))
    return findings


def documented_changes():
    if not DOCUMENTED.exists():
        return []
    return json.loads(DOCUMENTED.read_text()).get("documented", [])


# ---------------------------------------------------------------- baseline

def expectation_mismatches(dumps, meta):
    out = []
    for fid, entry in sorted(meta.items()):
        if "expect" not in entry or fid not in dumps:
            continue
        actual = reading(dumps[fid])
        if actual != entry["expect"]:
            out.append((fid, entry["expect"], actual, last_line(dumps[fid].get("error"))
                        or "; ".join(dumps[fid].get("validate") or [])))
    return out


def standing_findings(dumps, meta):
    """Fixtures whose header records something the current build does that
    looks wrong -- each confirmed against the dump, not just quoted."""
    out = {}
    for fid, entry in sorted(meta.items()):
        if not entry.get("finding") or fid not in dumps:
            continue
        field = entry.get("finding-check")
        if field:
            value = dumps[fid].get(field)
            confirmed = bool(value) and value != "ok"
        else:
            confirmed = reading(dumps[fid]) == entry.get("expect")
        if confirmed:
            out.setdefault(entry["finding"], []).append(fid)
    return out


def summarise(dumps, meta):
    counts = {}
    for fid, dump in dumps.items():
        group = meta.get(fid, {}).get("group", fid.split("/")[0])
        counts.setdefault(group, {}).setdefault(reading(dump), 0)
        counts[group][reading(dump)] += 1
    return counts


def dirty_tracked_files():
    proc = subprocess.run(["git", "diff", "--name-only", "HEAD"], cwd=REPO, capture_output=True, text=True)
    return sorted(line for line in proc.stdout.splitlines() if line.strip())


def uncovered_keys(dumps, meta):
    """Leaves of this build's own default config that no fixture sets.

    Lists are whole leaves here (app_rules, workspace_rules), and so is the
    per-display map, each of which has a group of its own."""
    keyed = {entry.get("key") for entry in meta.values() if entry.get("key")}
    default = dumps.get("builtin/default", {}).get("effective") or {}
    leaves = flatten("", default, {})
    return sorted(path for path in leaves if path not in keyed)


def baseline(args):
    status, version, output = run_test("record")
    if status != 0 or not version:
        print("config-compat: the dump test failed; nothing recorded")
        return 2
    print(f"config-compat: measured rift {version} (offline, from this checkout)")
    for path in dirty_tracked_files():
        print(f"  uncommitted in the checkout measured: {path}")
    target = BASELINES / version
    dumps = load_dumps(target / "offline")
    meta = fixture_meta()
    mismatches = expectation_mismatches(dumps, meta)
    uncovered = uncovered_keys(dumps, meta)
    fork_only = fork_only_analysis(dumps)
    (target / "fork_only.json").write_text(json.dumps(fork_only, indent=2, sort_keys=True) + "\n")
    summary = {
        "version": version,
        # A shared checkout is rarely clean. Which tracked files differed
        # from the commit says whether the config code measured is the
        # commit's own.
        "dirty_tracked_files": dirty_tracked_files(),
        "fixtures": len([fid for fid in dumps if not fid.startswith("builtin/")]),
        "outcomes": summarise(dumps, meta),
        "standing_findings": standing_findings(dumps, meta),
        "expectation_mismatches": [list(m) for m in mismatches],
        "keys_without_fixtures": uncovered,
    }
    (target / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(f"config-compat: wrote {len(dumps)} dumps to {target.relative_to(REPO)}/offline")
    for group, outcomes in sorted(summary["outcomes"].items()):
        print(f"  {group:16} " + ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())))
    print_fork_only(fork_only)
    print("standing findings (each confirmed by its fixture's dump):")
    for finding, fids in summary["standing_findings"].items():
        print(f"  - {finding} [{len(fids)}: {', '.join(fids[:3])}{', ...' if len(fids) > 3 else ''}]")
    if uncovered:
        print(f"config-compat: {len(uncovered)} key(s) of this build's default config have no fixture: "
              + ", ".join(uncovered))
        print("Add them to SCHEMA in generate.py.")
    if mismatches:
        print(f"config-compat: {len(mismatches)} fixture(s) read differently from what generate.py expected:")
        for fid, expected, actual, why in mismatches:
            print(f"  {fid}: expected {expected}, got {actual}: {why[:120]}")
        print("Fix the expectation in generate.py or report the behaviour; the baseline is written either way.")
    return 1 if mismatches or uncovered else 0


# ------------------------------------------------------------------- check

def check(args):
    against = Path(args.against) if args.against else newest("offline")
    if against is None:
        print("config-compat: no baseline to check against; run --baseline first")
        return 2
    offline = against / "offline" if (against / "offline").is_dir() else against
    with tempfile.TemporaryDirectory(prefix="config-compat-") as scratch:
        status, version, _ = run_test("dump", scratch)
        if status != 0 or not version:
            print("config-compat: the dump test failed")
            return 2
        print(f"config-compat: measured rift {version}; baseline {offline.parent.name}")
        current = load_dumps(scratch)
    baseline_dumps = load_dumps(offline)
    findings = classify(baseline_dumps, current, fixture_meta(), documented_changes())
    findings.print()
    regressions = findings.regressions()
    print(f"config-compat: {len(regressions)} regression(s), "
          f"{len(findings.items) - len(regressions)} change(s) to review, "
          f"{len(current)} dumps compared")
    return 1 if regressions else 0


# ---------------------------------------------------------------- selftest

def selftest(args):
    """Inject one fault of every kind --check promises to catch into a copy of
    the newest baseline, and require each to come back as that finding --
    and nothing else to: the untouched fixtures must compare clean, which is
    also the proof that two runs of the same build agree."""
    source = newest("offline")
    if source is None:
        print("config-compat: no baseline to mutate; run --baseline first")
        return 2
    with tempfile.TemporaryDirectory(prefix="config-compat-selftest-") as scratch:
        scratch = Path(scratch)
        mutated = scratch / "mutated"
        shutil.copytree(source / "offline", mutated)
        current_dir = scratch / "current"
        status, version, _ = run_test("dump", current_dir)
        if status != 0:
            print("config-compat: the dump test failed")
            return 2
        print(f"config-compat: selftest of rift {version} against a mutated copy of {source.name}")
        current = load_dumps(current_dir)

        def dump(fid):
            return json.loads((mutated / f"{fid}.json").read_text())

        def put(fid, value):
            (mutated / f"{fid}.json").write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")

        def first(predicate, label):
            for fid in sorted(current):
                if predicate(fid, current[fid]):
                    return fid
            raise SystemExit(f"selftest: no fixture to {label}")

        faults = []
        # A key newly rejected: the baseline claims a fixture this build rejects was read fine.
        rejected = "generated/key/settings.space_switch_method/bad_variant"
        accepted = dump("generated/key/settings.space_switch_method/valid-auto")
        put(rejected, accepted)
        faults.append(("newly rejected", rejected, REGRESSION))
        # A default that changed.
        default = dump("builtin/default")
        default["effective"]["settings"]["layout"]["mode"] = "stack"
        put("builtin/default", default)
        faults.append(("default changed", "builtin/default", REGRESSION))
        # The developer's own config read differently.
        host = dump("dev/host")
        host["effective"]["settings"]["layout"]["gaps"]["outer"]["top"] = 9.0
        put("dev/host", host)
        faults.append(("value read differently", "dev/host", REGRESSION))
        # An error message that changed.
        message = "generated/key/settings.animate/bad_type-yes"
        changed = dump(message)
        changed["error"] += "\n(selftest)"
        put(message, changed)
        faults.append(("error message changed", message, REVIEW))
        # A hotkey spelling newly unparsable.
        hotkey = "generated/hotkey/hyper"
        put(hotkey, dump("generated/hotkey/alt"))
        faults.append(("hotkey newly unparsable", hotkey, REGRESSION))
        # An action form that no longer parses.
        action = "generated/action/unknown-far"
        put(action, dump("generated/action/toggle_stack"))
        faults.append(("action form no longer parses", action, REGRESSION))
        # An action variant missing from the build.
        commands = dump("builtin/commands")
        commands["layout"]["zz_selftest_removed"] = {"bare": "ok", "empty_table": "ok"}
        put("builtin/commands", commands)
        faults.append(("action variant missing", "builtin/commands", REGRESSION))
        # A config that newly fails validate.
        invalid = first(lambda fid, d: fid.startswith("generated/key/") and d.get("validate"), "fail validate")
        clean = dump(invalid)
        clean["validate"] = []
        put(invalid, clean)
        faults.append(("newly fails validate", invalid, REGRESSION))
        # A key newly dropped as unknown.
        put("generated/unknown/settings/line", dict(dump("generated/unknown/settings/line"), warnings=[]))
        faults.append(("key now dropped as unknown", "generated/unknown/settings/line", REGRESSION))
        # A binding that reads differently.
        binding = dump("dev/guest")
        for row in binding["bindings"]:
            if row["hotkey"] == "Alt + H":
                row["command"] = {"move_focus": "right"}
        put("dev/guest", binding)
        faults.append(("binding reads differently", "dev/guest", REGRESSION))
        # The JSON round trip behind `config set` breaking.
        trip = first(lambda fid, d: isinstance(d.get("json_round_trip"), dict), "break the JSON round trip")
        whole = dump(trip)
        whole["json_round_trip"] = "ok"
        put(trip, whole)
        faults.append(("json_round_trip broke", trip, REGRESSION))
        # A setting a fixture makes that stops taking effect.
        effect = "generated/key/settings.layout.mode/valid-bsp"
        took = dump(effect)
        took["effective_delta"]["settings.layout.zz_selftest_key"] = True
        put(effect, took)
        faults.append(("setting no longer takes effect", effect, REGRESSION))

        findings = classify(load_dumps(mutated), current, fixture_meta(), [])
        live_faults = selftest_live()
        caught, failed = [], []
        for kind, fid, severity in faults:
            hit = [f for f in findings.items if f["fixture"] == fid and f["kind"].startswith(kind)
                   and f["severity"] == severity]
            (caught if hit else failed).append((kind, fid, severity))
        expected = {(fid, kind) for kind, fid, _ in faults}
        stray = [f for f in findings.items
                 if not any(f["fixture"] == fid and f["kind"].startswith(kind) for fid, kind in expected)]
        for kind, fid, severity in caught:
            print(f"  caught   {severity:10} {kind} in {fid}")
        for kind, fid, severity in failed:
            print(f"  MISSED   {severity:10} {kind} in {fid}")
        for item in stray:
            print(f"  STRAY    {item['severity']:10} {item['kind']} in {item['fixture']}: {item['what']}")

        # The Rust side's own comparison must fail on the mutated copy and
        # pass on the untouched one.
        raw_status, _, raw_output = run_test("check", mutated, quiet=True)
        raw_named = [fid for _, fid, _ in faults if f"{fid}:" in raw_output]
        clean_status, _, _ = run_test("check", source / "offline", quiet=True)
        print(f"  RIFT_CONFIG_COMPAT=check on the mutated copy: "
              f"{'failed, as it must' if raw_status else 'PASSED, which it must not'}; "
              f"named {len(set(raw_named))} of {len({fid for _, fid, _ in faults})} mutated fixtures")
        print(f"  RIFT_CONFIG_COMPAT=check on the untouched baseline: "
              f"{'passed' if clean_status == 0 else 'FAILED'}")
        ok = (not failed and not stray and raw_status != 0 and clean_status == 0
              and len(set(raw_named)) == len({fid for _, fid, _ in faults}) and live_faults is not False)
        live = "no live baseline" if live_faults is None else f"live comparison {'ok' if live_faults else 'FAILED'}"
        print(f"config-compat: selftest {'passed' if ok else 'FAILED'}: "
              f"{len(caught)} of {len(faults)} offline faults caught, {len(stray)} stray finding(s), {live}")
        return 0 if ok else 1


def selftest_live():
    """The live comparison against a mutated copy of the newest live.json:
    an invariant that broke, a key whose `config set` stopped round-tripping,
    and a changed save, each reported -- and the unmutated copy clean. None
    when there is no live baseline to mutate."""
    source = newest("live.json")
    if source is None:
        print("  (no live baseline: the live comparison is not selftested)")
        return None
    live = json.loads((source / "live.json").read_text())
    clean = compare_live(live, live, [])
    mutated = json.loads(json.dumps(live))
    mutated["verdicts"]["hot_reload_syntax_error_keeps_old_config"] = False
    key = sorted(mutated["set_round_trips"])[0]
    mutated["set_round_trips"][key]["ok"] = False
    mutated["save"]["comment_lines"] = 1
    findings = compare_live(live, mutated, [])
    wanted = [(REGRESSION, "live verdict changed", "hot_reload_syntax_error_keeps_old_config"),
              (REGRESSION, "set_round_trips changed", key), (REVIEW, "save changed", "save")]
    ok = not clean.items
    for severity, kind, what in wanted:
        hit = any(f["severity"] == severity and f["kind"] == kind and f["what"] == what for f in findings.items)
        print(f"  {'caught' if hit else 'MISSED'}   {severity:10} live: {kind} ({what})")
        ok = ok and hit
    if clean.items:
        print(f"  STRAY    the unmutated live baseline compared unclean: {len(clean.items)} finding(s)")
    return ok


# --------------------------------------------------------------- fork-only

def git_show(ref, path):
    proc = subprocess.run(["git", "show", f"{ref}:{path}"], cwd=REPO, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(f"config-compat: git show {ref}:{path} failed: {proc.stderr.strip()}")
    return proc.stdout


def default_file_keys(text):
    """Every key a rift.default.toml mentions, commented out or not.

    Commented keys belong to the commented table header above them when there
    is one; uncommented keys always to the real one, so a commented-out
    `#[settings.mouse]` does not swallow the `run_on_start` beneath it. The
    fields of an inline table -- `{ app_id = ..., floating = true }` in an
    `app_rules` example -- belong to the array key the example opened.
    """
    keys, real, commented, array = set(), "", None, None
    for raw in text.splitlines():
        line = raw.strip()
        is_comment = line.startswith("#")
        body = line.lstrip("#").strip()
        if not line or not is_comment:
            # A commented-out table ends with its block: a blank line, or
            # the first live line after it.
            commented = None
        header = re.match(r"^\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$", body)
        if header:
            table = normalise_path(header.group(1))
            keys.add(table)
            if is_comment:
                commented = table
            else:
                real, commented = table, None
            array = None
            continue
        table = (commented if commented is not None else real) if is_comment else real
        key = re.match(r'^("[^"]+"|[A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(.*)$', body)
        owner = array
        if key:
            name = key.group(1).strip('"')
            path = f"{table}.{name}" if table else name
            keys.add(path)
            value = key.group(2)
            if value.startswith("["):
                owner = path
                array = path if value.count("[") > value.count("]") else None
        elif body.startswith("]"):
            array = None
        if owner and "{" in body:
            inline = body[body.index("{"):]
            for field in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", inline):
                keys.add(f"{owner}.{field}")
    return keys


def normalise_path(path):
    """`virtual_workspaces.app_rules[3].app_id` -> `virtual_workspaces.app_rules.app_id`;
    a quoted display UUID becomes `*`."""
    path = re.sub(r"\[\d+\]", "", path)
    path = re.sub(r'\.?"[^"]*"', ".*", path)
    path = re.sub(r"\s+", "", path)
    return path.strip(".")


def rust_type_inner(ty):
    ty = ty.strip().rstrip(",")
    while True:
        match = re.match(r"^(?:Option|Vec|Box)<(.*)>$", ty)
        if match:
            ty = match.group(1).strip()
            continue
        match = re.match(r"^(?:[\w:]*::)?(?:HashMap|BTreeMap)<\s*String\s*,\s*(.*)>$", ty)
        if match:
            return match.group(1).strip().split("::")[-1], True
        return ty.split("::")[-1], False


def schema_paths(sources):
    """The dotted paths upstream's config structs accept, walked from ConfigSource."""
    structs = {}
    for text in sources:
        for match in re.finditer(r"pub struct (\w+)\s*(?:<[^>]*>)?\s*\{(.*?)\n\}", text, re.S):
            fields, flatten_next = [], False
            for line in match.group(2).splitlines():
                stripped = line.strip()
                if stripped.startswith("#[serde(") and "flatten" in stripped:
                    flatten_next = True
                    continue
                field = re.match(r"^pub (\w+):\s*(.+?),?$", stripped)
                if field:
                    fields.append((field.group(1), field.group(2), flatten_next))
                    flatten_next = False
            structs.setdefault(match.group(1), fields)
    paths = set()

    def walk(name, prefix, depth):
        for field, ty, flat in structs.get(name, []):
            inner, is_map = rust_type_inner(ty)
            if flat:
                walk(inner, prefix, depth + 1)
                continue
            path = f"{prefix}.{field}" if prefix else field
            paths.add(path)
            if inner in structs and depth < 10:
                walk(inner, f"{path}.*" if is_map else path, depth + 1)
            elif is_map:
                paths.add(f"{path}.*")

    walk("ConfigSource", "", 0)
    return paths


def enum_variants(text, enum):
    match = re.search(r"pub enum " + enum + r"\s*\{(.*?)\n\}", text, re.S)
    if not match:
        return set()
    names, rename = set(), None
    for line in match.group(1).splitlines():
        stripped = line.strip()
        renamed = re.match(r'#\[serde\(rename\s*=\s*"([^"]+)"\)\]', stripped)
        if renamed:
            rename = renamed.group(1)
            continue
        variant = re.match(r"^([A-Z][A-Za-z0-9]*)\s*(?:[,({]|$)", stripped)
        if variant:
            names.add(rename or re.sub(r"(?<!^)(?=[A-Z])", "_", variant.group(1)).lower())
            rename = None
    return names


def command_name(command):
    if isinstance(command, str):
        return command
    if isinstance(command, dict) and command:
        return sorted(command)[0]
    return json.dumps(command)


def fork_only_analysis(dumps):
    """Which keys and actions in the developer's config upstream does not have.

    `in_upstream_default` is the question the merge plan asks: does upstream's
    rift.default.toml mention the key at all, commented out or not.
    `in_upstream_schema` is the sharper one: does any upstream struct declare
    it. Every struct there is deny_unknown_fields, so a key missing from the
    schema is a key upstream's parser refuses.
    """
    commit = subprocess.run(["git", "rev-parse", "--short=12", UPSTREAM_REF], cwd=REPO, capture_output=True,
                            text=True).stdout.strip()
    default_keys = default_file_keys(git_show(UPSTREAM_REF, "rift.default.toml"))
    schema = schema_paths([git_show(UPSTREAM_REF, "src/common/config/types.rs")])
    wm = git_show(UPSTREAM_REF, "src/actor/wm_controller.rs")
    protocol = git_show(UPSTREAM_REF, "crates/rift-protocol/src/commands.rs")
    upstream_actions = set()
    for text, enum in [(wm, "WmCmd"), (wm, "ConfiguredLayoutCommand"), (protocol, "LayoutCommand"),
                       (protocol, "ReactorCommand"), (protocol, "MetricsCommand")]:
        upstream_actions |= enum_variants(text, enum)

    result = {"upstream_ref": UPSTREAM_REF, "upstream_commit": commit, "configs": {}}
    # The whole command vocabulary, not just the developer's: this build's
    # enums as their deserialisers list them against upstream's as its
    # source declares them.
    ours = set()
    for enum, variants in (dumps.get("builtin/commands") or {}).items():
        if isinstance(variants, dict):
            ours |= set(variants)
    result["commands"] = {
        "fork_only": sorted(ours - upstream_actions),
        "upstream_only": sorted(upstream_actions - ours),
    }
    for config in ["dev/host", "dev/guest"]:
        dump = dumps.get(config)
        if not dump or dump.get("outcome") != "accepted":
            continue
        settings = {}
        for raw in dump.get("source_keys") or []:
            if raw.startswith("keys.") or raw.startswith("modifier_combinations."):
                continue
            path = normalise_path(raw)
            entry = settings.setdefault(path, {"in_upstream_default": False, "in_upstream_schema": False})
            entry["in_upstream_default"] = path in default_keys or any(
                fnmatch.fnmatch(path, key.replace(".*", ".*")) for key in default_keys if "*" in key)
            entry["in_upstream_schema"] = path in schema or any(
                fnmatch.fnmatch(path, key) for key in schema if "*" in key)
        actions = {}
        for row in dump.get("bindings", []):
            name = command_name(row["command"])
            entry = actions.setdefault(name, {"in_upstream": name in upstream_actions, "bindings": []})
            entry["bindings"].append(row["hotkey"])
        for entry in actions.values():
            entry["bindings"].sort()
        result["configs"][config] = {
            "keys": settings,
            "actions": actions,
            "fork_only_keys": sorted(p for p, e in settings.items() if not e["in_upstream_default"]),
            "rejected_by_upstream_schema": sorted(p for p, e in settings.items() if not e["in_upstream_schema"]),
            "fork_only_actions": sorted(a for a, e in actions.items() if not e["in_upstream"]),
        }
    return result


def print_fork_only(result):
    host = result["configs"].get("dev/host")
    if not host:
        print("config-compat: the developer's host config did not parse; no fork-only analysis")
        return
    print(f"the developer's config against upstream {result['upstream_ref']} ({result['upstream_commit']}):")
    print(f"  {len(host['keys'])} keys set; not in upstream's rift.default.toml "
          f"({len(host['fork_only_keys'])}):")
    for path in host["fork_only_keys"]:
        mark = "" if host["keys"][path]["in_upstream_schema"] else "   <- no upstream struct declares it"
        print(f"    {path}{mark}")
    also = [p for p in host["rejected_by_upstream_schema"] if p not in host["fork_only_keys"]]
    if also:
        print("  in upstream's default file but declared by no upstream struct: " + ", ".join(also))
    print(f"  actions upstream does not have ({len(host['fork_only_actions'])}): "
          + ", ".join(f"{a} ({len(host['actions'][a]['bindings'])})" for a in host["fork_only_actions"]))
    commands = result.get("commands", {})
    print(f"  every fork-only command: {', '.join(commands.get('fork_only', []))}")
    print(f"  upstream-only commands: {', '.join(commands.get('upstream_only', []))}")


# -------------------------------------------------------------------- live

def run_live():
    env = dict(os.environ, HX_LOCK_WAIT=os.environ.get("HX_LOCK_WAIT", "3600"))
    command = [str(REPO / "scripts/vm-exec"), str(HERE / "live.py")]
    print(f"config-compat: {' '.join(command)} (HX_LOCK_WAIT={env['HX_LOCK_WAIT']})", flush=True)
    proc = subprocess.Popen(command, cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    lines = []
    for line in proc.stdout:
        sys.stdout.write(line)
        lines.append(line)
    proc.wait()
    text = "".join(lines)
    if LIVE_BEGIN not in text or LIVE_END not in text:
        print(f"config-compat: live.py produced no result (exit {proc.returncode})")
        return proc.returncode or 2, None
    payload = text.split(LIVE_BEGIN, 1)[1].split(LIVE_END, 1)[0]
    return proc.returncode, json.loads(payload)


def live_baseline(args):
    status, result = run_live()
    if result is None:
        return 2
    version = result["rift_version"]
    target = BASELINES / version
    target.mkdir(parents=True, exist_ok=True)
    (target / "live.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(f"config-compat: wrote {(target / 'live.json').relative_to(REPO)}")
    return status


def live_check(args):
    against = newest("live.json")
    if against is None:
        print("config-compat: no live baseline; run --live-baseline first")
        return 2
    status, result = run_live()
    if result is None:
        return 2
    old = json.loads((against / "live.json").read_text())
    print(f"config-compat: live, rift {result['rift_version']} against {against.name}")
    findings = compare_live(old, result, documented_changes())
    findings.print()
    regressions = findings.regressions()
    print(f"config-compat: live: {len(regressions)} regression(s), "
          f"{len(findings.items) - len(regressions)} change(s) to review")
    return 1 if regressions or status else 0


def compare_live(old, result, documented):
    findings = Findings(documented)
    for name in sorted(set(old.get("verdicts", {})) | set(result.get("verdicts", {}))):
        before, after = old.get("verdicts", {}).get(name), result.get("verdicts", {}).get(name)
        if before == after:
            continue
        severity = REGRESSION if before is True else REVIEW
        findings.add(severity, "live verdict changed", "live", name, before, after, path=f"live.{name}")
    for section in ["set_round_trips", "dedicated_setters", "invalid_sets"]:
        before, after = old.get(section, {}), result.get(section, {})
        for key in sorted(set(before) | set(after)):
            if before.get(key) == after.get(key):
                continue
            was_ok = (before.get(key) or {}).get("ok")
            still_ok = (after.get(key) or {}).get("ok")
            # A case that held its guarantee before and still holds it is not a
            # regression because its record changed: a refusal worded another
            # way, or a round trip that set a different value because the
            # default it starts from moved. Only a case that stopped holding is.
            severity = REGRESSION if was_ok and not still_ok else REVIEW
            findings.add(severity, f"{section} changed", "live", key, before.get(key), after.get(key),
                         path=f"live.{section}.{key}")
    for section in ["save", "reload", "hot_reload", "trap", "messages"]:
        if old.get(section) != result.get(section):
            findings.add(REVIEW, f"{section} changed", "live", section, None, None)
    return findings


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--baseline", action="store_true")
    modes.add_argument("--check", action="store_true")
    modes.add_argument("--selftest", action="store_true")
    modes.add_argument("--live-baseline", action="store_true")
    modes.add_argument("--live-check", action="store_true")
    parser.add_argument("--against", help="baseline directory (or its offline/) for --check")
    args = parser.parse_args()
    if args.baseline:
        return baseline(args)
    if args.check:
        return check(args)
    if args.selftest:
        return selftest(args)
    if args.live_baseline:
        return live_baseline(args)
    return live_check(args)


if __name__ == "__main__":
    sys.exit(main())
