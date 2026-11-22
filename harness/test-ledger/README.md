# test-ledger

A ledger of every test in the tree, so the upstream v0.8.6 merge cannot lose
one quietly. Host only: it runs `cargo test`, never rift, and never touches the
VM.

The merge conflicts in the files that hold most of this fork's tests
(`src/actor/reactor/tests.rs`, `src/layout_engine/engine.rs`,
`src/actor/spaces/tests.rs`, `src/layout_engine/engine/persistence/tests.rs`).
Taking upstream's side of a hunk deletes whatever fork tests sat inside it, and
`cargo test` stays just as green with fewer tests in it. So does a test
`#[ignore]`d "temporarily", a `mod` line only one side had, a `#[test]` that
left with the hunk above its function, a brace lost in the resolution, or a
trace file the replay test silently stopped finding. The ledger makes each of
those a failure with a name on it.

How real that is: `--simulate-merge theirs` merges v0.8.6 into a scratch clone
and takes upstream's side of every conflict. Against the a22e05e baseline that
loses **262 fork tests** -- 245 deleted outright (203 of them from
`reactor/tests.rs`), 17 left uncompiled because the `mod` lines for
`desktop_match.rs`, `tile_halo.rs` and `drop_overlay.rs` went with upstream's
side. Taking the fork's side instead (`ours`) leaves 7 files with unbalanced
braces and 44 fork tests inside them. Every one is named, with the commit that
added it.

## What it covers

`--baseline` records, for the tree it is pointed at:

- **Every test function** in `src/`, `crates/` and `tests/`, found by following
  `mod` declarations from each crate root the manifests define, so a file
  nothing declares is reported rather than counted. For each: its id
  (`crate::module::name`, libtest's name with the crate in front), file and
  line, attributes (`#[test]`, `#[ignore]`, `#[should_panic]`, `cfg`,
  `cfg_attr`), whether it compiles under a default `cargo test` (cfg
  evaluated, then checked against cargo's own `--list`), whether CI's
  `cargo test --locked` runs it, and a fingerprint of its body: a hash, token
  and assertion counts, and a sketch of its distinctive shingles for following
  renames.
- **Fork or upstream.** A test present in the merge base `c345d6a` (v0.5.10) is
  upstream's, including one the fork moved or renamed. Every other test is the
  fork's, and carries the commit that added it and that commit's subject, so a
  retirement can be judged against what the test was written to protect.
- **`#[cfg(test)]` modules**, with how many tests each holds, test-support
  modules with none included (`actor::reactor::testing`).
- **The recorded traces** in `tests/traces/` that `recorded_traces_replay_cleanly`
  replays: size, hash, the commit that added each, and what the replay test
  said about each one (events, frame writes, violations, divergence). That
  test passes when it replays nothing, so the ledger asks it per trace.
- **Results**: `cargo test --list` and `--list --ignored`, full runs with
  `RUST_TEST_THREADS=1` (three by default), one more with default threads, and
  per-test passed/failed/ignored/flaky/crashed. A binary that aborts is run
  again past the test that took it down.
- **Merge exposure**: for every file with fork tests, what upstream did to it by
  v0.8.6 (modified, deleted, renamed, unchanged, fork-only).

`--check` builds the same picture of another tree and compares. Findings, not a
diff:

| level | means | examples |
|---|---|---|
| FAIL | exits 1 | a fork test missing, `#[ignore]`d, cfg'd out, no longer declared, no longer a `#[test]`, absent from cargo's list, or unreadable in a file that no longer parses; any test newly failing, newly flaky, failing only under default threads, or listed and never run; a fork trace gone or not replayed; a retired.toml entry that does not hold up; conflict markers or unbalanced delimiters; a tree that does not compile |
| REVIEW | printed, exits 0 | an upstream test lost while upstream still has it; a fork test whose assertion count dropped; a trace re-recorded or replaying differently; a test file nothing declares; a stale or unmatched retired.toml entry; a retirement with no replacement |
| INFO | summarised | tests followed through a move or rename; new tests, split into those that arrived with v0.8.6 and those written here; upstream tests upstream dropped too |

A missing test is followed before it is called lost, most certain first: a
`[[moved]]` rule in retired.toml; the same path under a renamed crate; the same
name in another module with a body at least 50% similar (70% when the
candidate arrived with upstream); a different name with an identical body.
Anything weaker is a loss that names its nearest candidate: a fuzzy match never
excuses a fork test on its own.

What it does not do: judge whether a test still tests the right thing (it
flags a drop in assertion count and nothing subtler), see tests a macro
generates (it reports any that cargo lists and the scan did not find), or run
the VM harnesses. It reads source with a small structural scanner rather than
a Rust parser, cross-checked two ways: against cargo's `--list` (it agrees on
every test in this tree, the merge base and v0.8.6), and against a brace-blind
scan for test attributes that still works on a file the merge left broken.

## Running it

```bash
harness/test-ledger/ledger.py --selftest              # ~10 s: watch --check fail on purpose
harness/test-ledger/ledger.py --check --static        # ~2 s: source only, works mid-merge
harness/test-ledger/ledger.py --check                 # ~30 s: also build, one serial and one parallel run
harness/test-ledger/ledger.py --simulate-merge theirs # ~5 s: price a take-upstream resolution
harness/test-ledger/ledger.py --baseline --rev HEAD   # ~1.5 min: record a clean export of HEAD
harness/test-ledger/ledger.py --baseline              # record the working tree as it is
```

`-v` lists everything a finding summarises, `--against <name>` picks a baseline
other than the newest, `--json <path>` writes the findings for a script, and
`--rev <commit>` makes `--check` or `--baseline` measure a clean export of that
commit instead of the working tree. Needs Python 3.11+ for `tomllib`
(`/opt/homebrew/bin/python3`).

An export is `git archive` into `target/test-ledger/tree`, built into its own
`target/test-ledger/target` with CI's flags (`CARGO_INCREMENTAL=0`,
`-C debuginfo=0`); its first build takes a minute or two. It must never share
the checkout's `target/`: cargo names a workspace crate's artifacts by its path
relative to the workspace root, so an export elsewhere produces the same
artifact names, and `build.rs` bakes its `CARGO_MANIFEST_DIR` into the build
script with `env!()`. Sharing once left every `cargo test` in the checkout
compiling `src/osax` from a deleted export. The checkout's own runs use plain
`cargo test --locked`, which may wait on the shared target dir's lock.

Baselines land in `baseline/<git describe --tags --always --dirty>/`:
`tests.json` (the inventory, one test per line, sorted, no timestamps; a
re-record of the same commit is byte-identical) and `results.json` (statuses;
wall times live in its `timing` block, which nothing compares). `--check` uses
the newest by commit date. `--baseline` refuses to record a tree that fails
against the newest existing baseline unless given `--force`: a new baseline
must not be how a loss gets forgotten.

During the merge: run `--simulate-merge theirs` first to see which fork tests
sit in conflicting hunks, `--check --static` as often as you like while
resolving, and the full `--check` once the tree builds. The merge is not done
while either check fails.

## Retiring a test honestly

Every fork test the check reports lost needs one of two things: to come back,
or an entry in `retired.toml`:

```toml
[[retired]]
test = "rift_wm::actor::reactor::tests::display_archive::some_test"
reason = "v0.8.6 replaced the display record with X; the case it pinned is now Y"
replacement = "rift_wm::actor::reactor::display::tests::y_keeps_windows_home"
```

The check prints the commit that added the test and its subject: read it, and
write in `reason` what changed so that the behaviour it pinned no longer needs
pinning, or what pins it now. `replacement` must be a test that exists,
compiles and passes, a harness (`harness:<name>`), or `none`, which is
accepted but listed for review every time. Placeholder reasons ("temporarily",
"flaky", "todo", anything under 25 characters) are refused. An `#[ignore]`
needs the same entry as a deletion, because an ignored test protects exactly
as much as a deleted one. A trace is retired as `test = "trace:<file>.trace"`.

When upstream restructures a module and the fork's tests move with it, one
`[[moved]]` table (`from`, `to`, `reason`) follows every test under an id
prefix to the same name under another, however much the bodies were ported.
A test the rule does not find is still a loss.

## False failures and traps

- **Some `sys/` tests read the live window server** (memory note
  tests-read-live-window-server): an invented space id that collides with one
  of the developer's real desktops decides the test. None failed in any of the
  baseline's six runs, but a host-only failure in `sys::` or `display_archive`
  deserves a rerun before it is believed; `--check` reruns every failure twice
  and calls one that passed a flake.
- **CI does not set `RUST_TEST_THREADS=1`.** `.github/workflows/test.yml` runs
  a bare `cargo test --locked` with default threads. The ledger's verdicts come
  from single-threaded runs; a separate default-threads run catches what only
  parallelism breaks.
- **CI never runs the workspace members' tests.** A bare `cargo test` at the
  root selects the root package only, so `crates/rift-client` and
  `crates/rift-protocol` (14 tests) run only here, via `-p`.
- **Five upstream tests never compile**: `sys::cocoa::tests`, behind
  `#[cfg(feature = "custom-event-loop")]` on `mod cocoa;` in `src/sys.rs`.
  Recorded as not compiled; losing them is still reported.
- **After the merge most new tests are upstream's**; the check counts the ones
  v0.8.6 has and names only the ones written here.
- **A working-tree baseline records whatever is uncommitted** (its `dirty` list
  says what). Use `--rev` when other people are working in the checkout.
- **A file with unbalanced braces hides everything after the break** from the
  structural scan. The check says which file, and reports the tests still in
  it as unreadable rather than missing.
