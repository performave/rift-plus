"""--selftest: show that `ledger.py --check` fails when a test is lost.

Every case starts from the same place: a copy of the working tree and a
baseline recorded from that copy, so the untouched control has nothing to
report. Each case then does one thing a careless conflict resolution does --
deletes a fork test, ignores one, drops a `mod tests;` line, lets one start
failing -- and asserts that --check says so, at the right severity, about the
right test. A harness nobody has seen fail has not been shown to test
anything.

No cargo here: results are synthesised, so the run takes seconds and proves
the comparison, not the build. The cargo parsing has its own cases at the end,
fed with captured libtest output.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(L, args) -> int:
    tmp = Path(tempfile.mkdtemp(prefix="test-ledger-selftest-"))
    try:
        return _run(L, tmp, args.verbose)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _copy_tree(L, dest: Path) -> None:
    for top in L.SCAN_DIRS:
        if (L.REPO / top).is_dir():
            shutil.copytree(L.REPO / top, dest / top,
                            ignore=shutil.ignore_patterns("target", ".*"))
    for f in ("Cargo.toml", "Cargo.lock"):
        shutil.copy2(L.REPO / f, dest / f)


def _results_for(inv) -> dict:
    """What cargo would say about an inventory if every compiled test passed."""
    listed = sorted(t for t, r in inv.tests.items() if r["compiled"] is not False)
    replay = {name: {"events": 100, "requests": 0, "writes": 0, "violations": 0,
                     "after_divergence": 0, "unanswered": 0, "drifted": 0, "diverged": False}
              for name in inv.traces}
    return {"listed": listed, "listed_ignored": [], "status": {t: "passed" for t in listed},
            "flaky": {}, "trace_replay": {"traces": replay}}


def _run(L, tmp: Path, verbose: bool) -> int:
    tree = tmp / "tree"
    _copy_tree(L, tree)
    inv0 = L.inventory(L.WorkTree(tree))
    L.attribute(inv0, L.inventory(L.GitTree(L.MERGE_BASE)), set(L.tree_meta().get("dirty", [])))
    bdir = tmp / "baseline" / "selftest"
    L.dump(bdir / "tests.json", L.build_tests_doc({"describe": "selftest", "commit": "selftest",
                                                   "commit_date": ""}, inv0, {}, set()))
    L.dump(bdir / "results.json", _results_for(inv0))
    base = L.load_baseline(bdir)
    upstream = L.upstream_inventory()
    tests = inv0.tests

    def pick(*preds):
        for pred in preds:
            for tid in sorted(tests):
                if pred(tid, tests[tid]):
                    return tid
        raise SystemExit("selftest: no test in the tree fits a case; the tree is too unlike main")

    def fork(r):
        return r.get("origin") == "fork" and r["compiled"] is True and r["body"]["asserts"] >= 1 \
            and r["body"]["tokens"] >= 60

    victim = pick(lambda t, r: fork(r) and r["file"] == "src/actor/reactor/tests.rs"
                  and r["module"].count("::") >= 3, lambda t, r: fork(r))
    other = pick(lambda t, r: fork(r) and r["file"] != tests[victim]["file"] and t != victim,
                 lambda t, r: fork(r) and t != victim)
    spare = pick(lambda t, r: fork(r) and t not in (victim, other))
    upstream_test = pick(lambda t, r: r.get("origin") == "upstream" and r["compiled"] is True
                         and r["file"] != tests[victim]["file"])
    traces = sorted(n for n, tr in inv0.traces.items() if tr.get("origin") == "fork")
    victim_module = victim.rsplit("::", 1)[0]
    moved_module = "::".join(x for x in (tests[victim]["crate"], L.file_module(inv0, tests[victim]["file"]),
                                         "selftest_moved") if x)
    subject = tests[victim]["added"]["subject"]

    def edit(rel, change):
        path = tree / rel
        old = path.read_text()
        new = change(old)
        assert new != old, f"selftest edit to {rel} changed nothing"
        path.write_text(new)
        return lambda: path.write_text(old)

    def span(tid):
        return inv0.spans[tid]

    def delete(tid):
        rel, start, _, end = span(tid)
        return edit(rel, lambda s: s[:start] + s[end:])

    def insert_attr(tid, attr):
        rel, start, _, _ = span(tid)
        return edit(rel, lambda s: s[:start] + attr + "\n    " + s[start:])

    def strip_test_attr(tid):
        rel, start, fn_at, _ = span(tid)
        return edit(rel, lambda s: s[:start] + re.sub(r"#\[test\]\s*", "", s[start:fn_at], count=1)
                    + s[fn_at:])

    def rename(tid, new, touch_body=False):
        rel, start, fn_at, end = span(tid)
        name = tests[tid]["name"]

        def change(s):
            text = s[start:end].replace(f"fn {name}", f"fn {new}", 1)
            if touch_body:
                brace = text.index("{", text.index(f"fn {new}"))
                text = text[:brace + 1] + "\n        let _selftest_edit = 1;" + text[brace + 1:]
            return s[:start] + text + s[end:]
        return edit(rel, change)

    def move_to_new_module(tid, rewrite=False):
        rel, start, fn_at, end = span(tid)

        def change(s):
            item = s[start:end]
            if rewrite:
                # What an API change does to a test: most of its body, new.
                brace = item.index("{", fn_at - start)
                item = item[:brace] + "{\n        let layout = selftest_new_api(9, 4);\n" \
                    "        assert_eq!(layout.slots(), 4, \"rewritten for the new engine\");\n    }"
            rest = s[:start] + s[end:]
            return rest + "\n#[cfg(test)]\nmod selftest_moved {\n    use super::*;\n\n    " + item + "\n}\n"
        return edit(rel, change)

    def conflict(tid):
        rel, start, _, end = span(tid)
        return edit(rel, lambda s: s[:start] + "<<<<<<< HEAD\n    " + s[start:end]
                    + "\n=======\n>>>>>>> v0.8.6\n" + s[end:])

    def unclose(tid):
        rel, start, _, _ = span(tid)
        return edit(rel, lambda s: s[:start] + "fn selftest_debris() {\n    " + s[start:])

    def gut(tid):
        rel, _, fn_at, end = span(tid)

        def change(s):
            brace = s.index("{", fn_at)
            return s[:brace] + "{\n        let _ = 0;\n    }" + s[end:]
        return edit(rel, change)

    def drop_mod_decl(rel, name):
        sc = L.scan((tree / rel).read_text())
        md = next((m for m in sc.mods if m.name == name and not m.inline), None)
        if md is None:
            raise SystemExit(f"selftest: {rel} no longer declares `mod {name};`")
        return edit(rel, lambda s: s[:md.start] + s[md.end:])

    def remove_file(rel):
        path = tree / rel
        data = path.read_bytes()
        path.unlink()
        return lambda: path.write_bytes(data)

    # A module declared out of line, with fork tests in it, so dropping the
    # declaration takes real fork tests with it.
    decl = None
    for t in L.discover_targets(L.WorkTree(tree)):
        for rel, modpath, _ in L.walk(L.WorkTree(tree), t, lambda r: L.scan((tree / r).read_text())
                                      if (tree / r).is_file() else None, []):
            if decl is None and modpath and modpath[-1] == "tests" and any(
                    r["file"] == rel and r.get("origin") == "fork" for r in tests.values()):
                parent = next(p for p, mp, _ in L.walk(L.WorkTree(tree), t, lambda r: L.scan(
                    (tree / r).read_text()) if (tree / r).is_file() else None, [])
                    if mp == modpath[:-1])
                decl = (parent, rel)
    if decl is None:
        raise SystemExit("selftest: no out-of-line `mod tests;` holding fork tests")
    decl_parent, decl_file = decl
    decl_victim = next(t for t in sorted(tests) if tests[t]["file"] == decl_file
                       and tests[t].get("origin") == "fork")

    retired_path = tmp / "retired.toml"

    def retire(*entries):
        lines = []
        for e in entries:
            e = dict(e)
            lines.append(f"[[{e.pop('table', 'retired')}]]")
            lines.extend(f"{k} = {json.dumps(v)}" for k, v in e.items())
            lines.append("")
        retired_path.write_text("\n".join(lines))

    good_reason = ("upstream v0.8.6 replaced the code path this pinned; the replacement test "
                   "covers the same window ending up in the same slot")

    # Each case: name, what to change, what the results say, entries, and the
    # findings that must appear. A case expecting no FAIL also asserts that
    # none appears at all.
    cases = [
        ("control: the untouched copy reports nothing", None, None, [], [], False),
        ("a fork test deleted", lambda: delete(victim), None, [],
         [("FAIL", "missing", victim)], True),
        ("deleted, and retired honestly", lambda: delete(victim), None,
         [{"test": victim, "reason": good_reason, "replacement": spare}],
         [("INFO", "retired", victim)], False),
        ("deleted, retired to a replacement that does not exist", lambda: delete(victim), None,
         [{"test": victim, "reason": good_reason, "replacement": victim + "_nowhere"}],
         [("FAIL", "retired-invalid", victim)], True),
        ("deleted, retired with a placeholder reason", lambda: delete(victim), None,
         [{"test": victim, "reason": "temporarily disabled for the merge", "replacement": spare}],
         [("FAIL", "retired-invalid", victim)], True),
        ("deleted, retired with no replacement", lambda: delete(victim), None,
         [{"test": victim, "reason": good_reason, "replacement": "none"}],
         [("REVIEW", "retired", victim)], False),
        ("a fork test #[ignore]d", lambda: insert_attr(victim, "#[ignore]"), None, [],
         [("FAIL", "newly-ignored", victim)], True),
        ("#[ignore]d with a reason, and retired", lambda: insert_attr(
            victim, '#[ignore = "waiting on the v0.8.6 reactor"]'), None,
         [{"test": victim, "reason": good_reason, "replacement": "harness:test-ledger"}],
         [("INFO", "retired", victim)], False),
        ("its #[test] attribute removed", lambda: strip_test_attr(victim), None, [],
         [("FAIL", "lost-its-#[test]", victim)], True),
        ("renamed, body untouched", lambda: rename(victim, "selftest_renamed"), None, [],
         [("INFO", "moved", "")], False),
        ("renamed and edited", lambda: rename(victim, "selftest_renamed", touch_body=True), None,
         [], [("FAIL", "missing", victim)], True),
        ("moved to another module", lambda: move_to_new_module(victim), None, [],
         [("INFO", "moved", "")], False),
        ("moved and rewritten", lambda: (move_to_new_module(victim, rewrite=True)), None, [],
         [("FAIL", "missing", victim)], True),
        ("moved and rewritten, with a [[moved]] rule", lambda: move_to_new_module(victim, rewrite=True),
         None, [{"table": "moved", "from": victim_module + "::", "to": moved_module + "::",
                 "reason": good_reason}], [("INFO", "moved", "")], False),
        (f"`mod tests;` dropped from {decl_parent}", lambda: drop_mod_decl(decl_parent, "tests"),
         None, [], [("FAIL", "no-longer-compiled", decl_victim), ("REVIEW", "orphan-file", decl_file)],
         True),
        ("a fork test cfg'd out", lambda: insert_attr(other, '#[cfg(feature = "selftest-never")]'),
         None, [], [("FAIL", "no-longer-compiled", other)], True),
        ("conflict markers left in a file", lambda: conflict(victim), None, [],
         [("FAIL", "unresolved-conflict", "")], True),
        ("an unclosed brace left above a fork test", lambda: unclose(victim), None, [],
         [("FAIL", "unbalanced-delimiters", tests[victim]["file"]), ("FAIL", "unreadable", victim)], True),
        ("a fork test's assertions gutted", lambda: gut(victim), None, [],
         [("REVIEW", "asserts-dropped", victim)], False),
        ("an upstream test deleted", lambda: delete(upstream_test), None, [],
         [(None, None, upstream_test)], False),
        ("a passing test now fails", None, lambda r: r["status"].__setitem__(victim, "failed"), [],
         [("FAIL", "newly-failing", victim)], True),
        ("a stable test turns flaky", None, lambda r: (r["status"].__setitem__(other, "flaky"),
                                                        r["flaky"].__setitem__(other, {"passed": 2, "failed": 1})),
         [], [("FAIL", "newly-flaky", other)], True),
        ("a listed test never ran", None, lambda r: r["status"].__setitem__(other, "not_run"), [],
         [("FAIL", "did-not-run", other)], True),
        ("cargo stops listing a test the source still has", None,
         lambda r: (r["listed"].remove(other), r["status"].pop(other)), [],
         [("FAIL", "no-longer-compiled", other)], True),
        ("a test fails only under CI's parallelism", None,
         lambda r: r.__setitem__("parallel", {"differs": {other: "failed"}}), [],
         [("FAIL", "fails-in-parallel", other)], True),
        ("a fork trace deleted", lambda: remove_file(f"{L.TRACE_DIR}/{traces[0]}"), None, [],
         [("FAIL", "trace-missing", f"trace:{traces[0]}")], True),
        ("a trace the replay test skipped", None,
         lambda r: r["trace_replay"]["traces"].pop(traces[-1]), [],
         [("FAIL", "trace-not-replayed", f"trace:{traces[-1]}")], True),
        ("a stale retirement for a test that is still here", None, None,
         [{"test": spare, "reason": good_reason, "replacement": "none"}],
         [("REVIEW", "retired-stale", spare)], False),
    ]
    if not traces:
        cases = [c for c in cases if "trace" not in c[0]]

    print(f"selftest: {len(cases)} cases on a copy of the working tree "
          f"({len(tests)} tests, {sum(1 for r in tests.values() if r.get('origin') == 'fork')} fork)")
    print(f"          victim {victim}")
    failures = 0
    for name, mutate, results_change, entries, expect, expect_fail in cases:
        undo = mutate() if mutate else None
        try:
            inv = L.inventory(L.WorkTree(tree))
            results = _results_for(inv)
            if results_change:
                results_change(results)
            cur = L.snapshot_of(inv, "selftest", results)
            if entries:
                retire(*entries)
            elif retired_path.exists():
                retired_path.unlink()
            ledger, errors = L.load_retired(retired_path)
            F = L.compare(base, cur, ledger, errors, upstream)
        finally:
            if undo:
                undo()
        problems = []
        for level, code, about in expect:
            if not any((level is None or f.level == level) and (code is None or f.code == code)
                       and (about == "" or f.subject == about or about in " ".join(f.lines))
                       for f in F):
                problems.append(f"expected {level or '*'} {code or '*'} {about}")
        fails = [f for f in F if f.level == "FAIL"]
        if bool(fails) != expect_fail:
            problems.append(f"expected {'a' if expect_fail else 'no'} FAIL, got {len(fails)}")
        if name.startswith("a fork test deleted") and not any(subject in " ".join(f.lines) for f in fails):
            problems.append(f"the FAIL does not quote the commit subject {subject!r}")
        if problems:
            failures += 1
            print(f"  MISBEHAVED  {name}")
            for p in problems:
                print(f"              {p}")
            for f in F:
                print(f"              got {f.level} {f.code} {f.subject}")
        else:
            shown = ", ".join(sorted({f"{f.level} {f.code}" for f in F if f.level != "INFO"}) or
                              {"nothing to fail on"})
            print(f"  ok          {name}: {shown}")
            if verbose:
                L.print_findings(F, False)

    # The CLI end to end: exit status is what a reviewer's script will read.
    cli = [sys.executable, str(L.HERE / "ledger.py"), "--check", "--static", "--against",
           str(bdir), "--root", str(tree), "--retired", str(tmp / "none.toml")]
    clean = subprocess.run(cli, capture_output=True, text=True)
    undo = delete(victim)
    try:
        lost = subprocess.run(cli, capture_output=True, text=True)
    finally:
        undo()
    for label, proc, want in (("cli: untouched tree exits 0", clean, 0),
                              ("cli: a deleted fork test exits 1", lost, 1)):
        quoted = want == 0 or subject in proc.stdout
        if proc.returncode == want and quoted:
            print(f"  ok          {label}")
        else:
            failures += 1
            print(f"  MISBEHAVED  {label}: exit {proc.returncode}, wanted {want}"
                  + ("" if quoted else "; subject not quoted"))
            print("              " + "\n              ".join((proc.stdout + proc.stderr).splitlines()[-15:]))

    failures += _parser_cases(L)
    real = _real_merge_case(L, base)
    failures += real
    total = len(cases) + 2 + len(PARSER_CASES) + 1 + 1
    if failures:
        print(f"selftest: {failures} of {total} cases misbehaved; do not trust --check until they pass")
        return 1
    print(f"selftest: all {total} cases behaved; --check fails when it should")
    return 0


def _real_merge_case(L, base) -> int:
    """The real thing: upstream merged in, every conflict resolved to upstream.

    Synthetic mutations prove each finding can fire; this proves the check
    fires on a merge that actually loses tests, and that what it calls
    missing really is gone -- every name it reports must be absent from the
    merged tree as a `fn`, and every one it calls unreadable must still be in
    a file that does not parse.
    """
    try:
        L.git("rev-parse", "--verify", "--quiet", f"refs/tags/{L.UPSTREAM_TARGET}")
    except RuntimeError:
        print(f"  skipped     real merge: no {L.UPSTREAM_TARGET} tag here")
        return 0
    problems = []

    def inspect(clone, cur, F):
        # Every `fn name` in the merged tree, by plain text search: no
        # scanner, so the check is not marking its own homework.
        where: dict = {}
        for path in clone.rglob("*.rs"):
            rel = path.relative_to(clone).as_posix()
            if rel.split("/")[0] not in L.SCAN_DIRS:
                continue
            for name in re.findall(r"\bfn\s+([A-Za-z_]\w*)", path.read_text(errors="replace")):
                where.setdefault(name, set()).add(rel)
        for f in F:
            if f.level != "FAIL" or f.subject not in base.tests:
                continue
            name = base.tests[f.subject]["name"]
            found = where.get(name, set())
            if f.code == "missing" and found:
                problems.append(f"called missing but still in {sorted(found)[0]}: {f.subject}")
            if f.code == "unreadable" and base.tests[f.subject]["file"] not in found:
                problems.append(f"called unreadable but not in its file: {f.subject}")

    rev = L.git("rev-parse", "HEAD").strip()
    _, F = L.simulate("theirs", base, rev, {"retired": [], "moved": []}, [], inspect)
    lost = [f for f in F if f.level == "FAIL" and f.code in ("missing", "no-longer-compiled",
                                                             "unreadable", "lost-its-#[test]")]
    if not lost:
        problems.append("a take-upstream merge reported no lost fork test at all")
    if problems:
        print("  MISBEHAVED  real merge, every conflict to upstream:")
        for p in problems[:10]:
            print(f"              {p}")
        return 1
    print(f"  ok          real merge, every conflict to upstream: {len(lost)} fork tests reported "
          "lost, each confirmed gone or unreadable in the merged tree")
    return 0


# Captured shapes of libtest output the result parser must read right.
PARSER_CASES = [
    ("clean serial run", """\
     Running unittests src/lib.rs (target/debug/deps/rift_wm-31c4927a9452a42e)

running 3 tests
test a::one ... ok
test a::two ... FAILED
test a::three ... ignored, waiting on upstream

failures:

---- a::two stdout ----
test a::fake ... ok

failures:
    a::two

test result: FAILED. 1 passed; 1 failed; 1 ignored; 0 measured; 0 filtered out; finished in 0.01s
""", {"rift_wm::a::one": "passed", "rift_wm::a::two": "failed", "rift_wm::a::three": "ignored"}),
    ("stray stderr between name and status", """\
     Running unittests src/lib.rs (target/debug/deps/rift_wm-31c4927a9452a42e)

running 2 tests
test a::noisy ... 2026-11-22T00:00:00Z WARN something printed straight to fd 2
ok
test a::quiet - should panic ... ok

test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s
""", {"rift_wm::a::noisy": "passed", "rift_wm::a::quiet": "passed"}),
    ("a binary that aborts mid-run", """\
     Running unittests src/lib.rs (target/debug/deps/rift_wm-31c4927a9452a42e)

running 3 tests
test a::first ... ok
test a::aborts ... error: test failed, to rerun pass `--lib`

Caused by:
  process didn't exit successfully: `rift_wm-31c4927a9452a42e` (signal: 6, SIGABRT: process abort signal)
     Running unittests src/bin/rift-cli.rs (target/debug/deps/rift_cli-e04822ce06889010)

running 1 test
test b::fine ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s
""", {"rift_wm::a::first": "passed", "rift_wm::a::aborts": "crashed", "rift_cli::b::fine": "passed"}),
]


REPLAY_SAMPLE = """\
test actor::reactor::replay::trace_tests::recorded_traces_replay_cleanly ... a.trace: 1453 events, \
111 requests {"SetWindowFrame": 49}, 49 frame writes, 0 violations (38 after divergence), 9 unanswered, 3 drifted
  final: 1:0 floating
  diverged from the recording: line 812
b.trace: 250 events, 38 requests {"RefreshWindowInventory": 32}, 5 frame writes, 0 violations (1 after divergence), 54 unanswered, 10 drifted
ok
"""


def _parser_cases(L) -> int:
    failures = 0
    got = L.parse_replay(REPLAY_SAMPLE)
    want = {"a.trace": {"events": 1453, "requests": 111, "writes": 49, "violations": 0,
                        "after_divergence": 38, "unanswered": 9, "drifted": 3, "diverged": True},
            "b.trace": {"events": 250, "requests": 38, "writes": 5, "violations": 0,
                        "after_divergence": 1, "unanswered": 54, "drifted": 10, "diverged": False}}
    if got == want:
        print("  ok          parser: replay lines, the first sharing libtest's own line")
    else:
        failures += 1
        print(f"  MISBEHAVED  parser: replay lines: got {got}")
    for name, text, want in PARSER_CASES:
        got = {}
        for stem, b in L.parse_run(text).items():
            got.update({f"{stem}::{n}": s for n, s in b["status"].items()})
        if got == want:
            print(f"  ok          parser: {name}")
        else:
            failures += 1
            print(f"  MISBEHAVED  parser: {name}: got {got}, wanted {want}")
    return failures
