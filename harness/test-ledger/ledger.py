#!/usr/bin/env python3
"""Ledger of every test in rift, so the upstream merge cannot lose one quietly.

The v0.8.6 sync conflicts in the files that hold most of this fork's tests:
src/actor/reactor/tests.rs alone is seventeen thousand lines of them. Taking
upstream's side of a hunk deletes whatever fork tests sat inside it, and
nothing complains, because `cargo test` is just as green with fewer tests in
it. The same goes for a test `#[ignore]`d "temporarily" to get the merge
compiling, a `mod tests;` line that only one side had, or a `#[test]`
attribute that left with the hunk above its function.

So this keeps a ledger. `--baseline` records every test function in src/,
crates/ and tests/ -- where it lives, its attributes, whether the fork or
upstream wrote it and, for the fork's own, the commit that added it -- with
what `cargo test` made of each one. `--check` compares another tree with that
record and fails on any fork test that is gone, ignored, no longer compiled or
newly failing, unless retired.toml says why.

    harness/test-ledger/ledger.py --baseline          # inventory and four cargo runs
    harness/test-ledger/ledger.py --check             # against the newest baseline
    harness/test-ledger/ledger.py --check --static    # source only; works mid-merge
    harness/test-ledger/ledger.py --selftest          # watch --check fail on purpose

Host only: it runs `cargo test`, never rift, and never touches the VM.
"""

from __future__ import annotations

import argparse
import bisect
import fnmatch
import functools
import hashlib
import heapq
import json
import os
import platform
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit("ledger.py needs Python 3.11 or newer for tomllib; /opt/homebrew/bin/python3 is one")

import tomllib

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
BASELINES = HERE / "baseline"
RETIRED = HERE / "retired.toml"
SCHEMA = 1

# Where the fork left upstream (v0.5.10). A test present in this tree is
# upstream's; every other test in src/, crates/ and tests/ is the fork's.
MERGE_BASE = "c345d6a731a5566ffb9e3e5990ee2d51777c0422"
# What the sync merges in. After the merge, a new test this tree also has
# arrived with upstream rather than being written during the resolution.
UPSTREAM_TARGET = "v0.8.6"

SCAN_DIRS = ("src", "crates", "tests")
TRACE_DIR = "tests/traces"
REPLAY_TEST_NAME = "recorded_traces_replay_cleanly"
BASELINE_RUNS = 3

# Below these, two bodies are not the same test under a new name or path.
# Measured on this tree's distinctive-shingle sketches: a test's nearest
# unrelated neighbour in its own file sits at a median of 0.25 and a 90th
# percentile of 0.6, so a same-name candidate must clear 0.5 to be followed
# and one that arrived with upstream must clear 0.7. Anything weaker is
# reported as a loss with its nearest candidate named, for a person to judge.
SAME_NAME_MIN = 0.50
SAME_NAME_UPSTREAM_MIN = 0.70
RENAME_MIN = 0.45
EXACT_MIN_TOKENS = 20

GIT_ENV = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C")

# Where cargo runs, and the commit the fork's history is read up to. The
# working tree by default; `--rev` points both at a clean export of one
# commit instead, so other people's uncommitted files stay out of the record.
CARGO_ROOT = REPO
HISTORY_REV = "HEAD"
# An export always lands at this one path and builds into its own target dir.
# Never into the checkout's: cargo hashes a workspace crate by its path
# relative to the workspace root, so an export at another path produces the
# *same* artifact names as the checkout, and build.rs bakes its own
# CARGO_MANIFEST_DIR in with env!(). Sharing target/ once left the checkout's
# build script compiling src/osax from a deleted export, and every
# `cargo test` in the checkout failed until rift-wm was cleaned and rebuilt.
EXPORTS = REPO / "target" / "test-ledger"


def git(*args: str, check: bool = True, repo: Path = REPO) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          env=GIT_ENV)
    if check and proc.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout.decode("utf-8", "replace")


def note(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------- lexing

_LEX = re.compile(r"""//|/\*|(?<![A-Za-z0-9_])(?:br|cr|r)(\#*)"|"|'""")
_BLOCK = re.compile(r"/\*|\*/")
_STR_END = re.compile(r'\\.|"', re.S)
_NOT_NL = re.compile(r"[^\n]")


def mask(src: str, keep_strings: bool = False) -> str:
    """Blank out comments and, unless told otherwise, string and char contents.

    Offsets and newlines survive, so a position found in the masked text
    indexes the original and line numbers still hold. Everything structural
    below -- brace matching above all -- runs on masked text, because a `{` in
    a format string or a doc comment would otherwise close a module early.
    """
    pieces: list[str] = []
    last = 0
    pos = 0
    n = len(src)

    def blank(a: int, b: int) -> None:
        nonlocal last
        if b > a:
            pieces.append(src[last:a])
            pieces.append(_NOT_NL.sub(" ", src[a:b]))
            last = b

    while True:
        m = _LEX.search(src, pos)
        if not m:
            break
        tok, start = m.group(0), m.start()
        if tok == "//":
            end = src.find("\n", start)
            end = n if end < 0 else end
            blank(start, end)
            pos = end
        elif tok == "/*":
            depth, end = 1, start + 2
            while depth:
                b = _BLOCK.search(src, end)
                if not b:
                    end = n
                    break
                depth += 1 if b.group(0) == "/*" else -1
                end = b.end()
            blank(start, end)
            pos = end
        elif tok == '"':
            end = start + 1
            while True:
                s = _STR_END.search(src, end)
                if not s:
                    end = n
                    break
                if s.group(0) == '"':
                    end = s.start()
                    break
                end = s.end()
            if not keep_strings:
                blank(start + 1, end)
            pos = end + 1
        elif tok == "'":
            if src.startswith("\\", start + 1):
                end = src.find("'", start + 3)
                end = n if end < 0 else end
                if not keep_strings:
                    blank(start + 1, end)
                pos = end + 1
            elif start + 2 < n and src[start + 2] == "'" and src[start + 1] != "\n":
                if not keep_strings:
                    blank(start + 1, start + 2)
                pos = start + 3
            else:
                # A lifetime or a loop label, not a literal.
                pos = start + 1
        else:
            close = '"' + m.group(1)
            end = src.find(close, m.end())
            end = n if end < 0 else end
            if not keep_strings:
                blank(m.end(), end)
            pos = end + len(close)
    pieces.append(src[last:])
    return "".join(pieces)


_PAIR = {"{": "}", "(": ")", "[": "]"}
_PAIR_RE = {o: re.compile(re.escape(o) + "|" + re.escape(c)) for o, c in _PAIR.items()}


def _closing(masked: str, at: int) -> int:
    opener = masked[at]
    depth = 0
    for m in _PAIR_RE[opener].finditer(masked, at):
        depth += 1 if m.group(0) == opener else -1
        if depth == 0:
            return m.start()
    return len(masked) - 1


def split_top(text: str) -> list[str]:
    """Split on the commas that are not inside brackets or strings."""
    masked = mask(text)
    parts, depth, last = [], 0, 0
    for i, ch in enumerate(masked):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[last:i])
            last = i + 1
    parts.append(text[last:])
    return [p.strip() for p in parts if p.strip()]


# ------------------------------------------------------------------ scanning

_TOK = re.compile(r"#\s*!?\s*\[|\bmod\b|\bfn\b|\bmacro_rules\b|[{};]")
_MOD = re.compile(r"mod\s+(?:r#)?([A-Za-z_]\w*)\s*([{;])")
_FN = re.compile(r"fn\s+(?:r#)?([A-Za-z_]\w*)")
_MACRO = re.compile(r"macro_rules\s*!\s*(?:r#)?[A-Za-z_]\w*\s*([{(\[])")
_SIG = re.compile(r"[()\[\]{};]")
_ATTR_PATH = re.compile(r"#!?\[\s*((?:r#)?[A-Za-z_]\w*(?:\s*::\s*[A-Za-z_]\w*)*)")


@dataclass
class FnItem:
    name: str
    mods: tuple          # inline modules around it, within its file
    scope_attrs: list    # those modules' attributes, outermost first
    attrs: list          # its own outer attributes
    line: int
    in_module: bool      # directly inside a module, where libtest looks
    start: int           # its first attribute, or `fn` when it has none
    fn_at: int
    end: int             # one past the closing brace
    body: str


@dataclass
class ModItem:
    name: str
    mods: tuple
    scope_attrs: list
    attrs: list          # outer attributes, plus inner ones for an inline module
    line: int
    inline: bool
    start: int
    end: int             # one past `;` for a declaration, past `{` for a block


@dataclass
class Scan:
    inner_attrs: list
    fns: list
    mods: list
    balance: tuple = (0, 0, 0)   # unclosed { ( [ ; nonzero means the file does not parse
    loose: tuple = ()            # every name a test attribute sits on, structure or not


# A test attribute, any attributes after it, then `fn name`: found without
# following braces at all, so it still works on a file merge debris has left
# unbalanced, where the structural scan loses everything after the break.
_LOOSE = re.compile(r"#\s*\[\s*(?:[A-Za-z_]\w*\s*::\s*)*(?:test|rstest|test_case)\b[^\]]*\]\s*"
                    r"(?:#\s*\[[^\]]*\]\s*)*(?:pub(?:\s*\([^)]*\))?\s+)?(?:(?:async|const|unsafe)\s+)*"
                    r"fn\s+(?:r#)?([A-Za-z_]\w*)")


_SCANS: dict[str, Scan] = {}


def norm_attr(text: str) -> str:
    t = " ".join(text.split())
    t = re.sub(r"^#\s*(!?)\s*\[\s*", r"#\1[", t)
    return re.sub(r"\s*\]$", "]", t)


def attr_path(attr: str) -> str:
    m = _ATTR_PATH.match(attr)
    return re.sub(r"\s+", "", m.group(1)) if m else ""


def attr_args(attr: str) -> str | None:
    m = _ATTR_PATH.match(attr)
    if not m:
        return None
    rest = attr[m.end():].strip()
    if rest.startswith("(") and rest.endswith(")]"):
        return rest[1:-2]
    return None


def scan(src: str) -> Scan:
    """Find every function and module in one file, with their attributes.

    A small structural reader, not a parser: it knows braces, attributes, `mod`
    and `fn`, and skips function bodies and macro_rules definitions whole.
    That is all libtest needs too -- a test is a function with a test
    attribute sitting directly in a module -- and it keeps working on a file
    that is mid-conflict and will not compile.
    """
    key = hashlib.sha1(src.encode("utf-8", "surrogatepass")).hexdigest()
    hit = _SCANS.get(key)
    if hit is not None:
        return hit
    masked = mask(src)
    newlines = [m.start() for m in re.finditer("\n", masked)]

    def line_of(i: int) -> int:
        return bisect.bisect_left(newlines, i) + 1

    stack: list[tuple] = []          # ("mod", name, attrs) or ("block", None, None)
    pending: list[tuple] = []        # (attribute text, offset)
    fns: list[FnItem] = []
    mods: list[ModItem] = []
    inner: list[str] = []
    pos = 0
    while True:
        m = _TOK.search(masked, pos)
        if not m:
            break
        tok, at = m.group(0), m.start()
        if tok[0] == "#":
            close = _closing(masked, m.end() - 1)
            text = norm_attr(src[at:close + 1])
            if "!" in tok:
                # An inner attribute belongs to the module it sits in.
                if not stack:
                    inner.append(text)
                elif stack[-1][0] == "mod":
                    stack[-1][2].append(text)
            else:
                pending.append((text, at))
            pos = close + 1
            continue
        mods_here = tuple(f[1] for f in stack if f[0] == "mod")
        in_module = all(f[0] == "mod" for f in stack)
        scope_attrs = [a for f in stack if f[0] == "mod" for a in f[2]]
        attrs = [p[0] for p in pending]
        first = pending[0][1] if pending else at
        if tok == "mod":
            mm = _MOD.match(masked, at)
            if mm:
                inline = mm.group(2) == "{"
                item = ModItem(mm.group(1), mods_here, scope_attrs, attrs, line_of(at),
                               inline, first, mm.end())
                if in_module:
                    mods.append(item)
                if inline:
                    stack.append(("mod", mm.group(1), item.attrs))
                pending = []
                pos = mm.end()
            else:
                pos = m.end()
            continue
        if tok == "fn":
            fm = _FN.match(masked, at)
            if not fm:
                pos = m.end()
                continue
            depth, j = 0, None
            for s in _SIG.finditer(masked, fm.end()):
                ch = s.group(0)
                if ch in "([":
                    depth += 1
                elif ch in ")]":
                    depth -= 1
                elif depth <= 0:
                    j = s.start()
                    break
            if j is None:
                break
            if masked[j] == "{":
                close = _closing(masked, j)
                fns.append(FnItem(fm.group(1), mods_here, scope_attrs, attrs, line_of(at),
                                  in_module, first, at, close + 1, src[j:close + 1]))
                pos = close + 1
            elif masked[j] == ";":
                pos = j + 1
            else:
                pos = j
            pending = []
            continue
        if tok == "macro_rules":
            mm = _MACRO.match(masked, at)
            pos = _closing(masked, mm.end() - 1) + 1 if mm else m.end()
            pending = []
            continue
        if tok == "{":
            stack.append(("block", None, None))
        elif tok == "}" and stack:
            stack.pop()
        pending = []
        pos = m.end()
    balance = tuple(masked.count(o) - masked.count(c) for o, c in (("{", "}"), ("(", ")"), ("[", "]")))
    result = Scan(inner, fns, mods, balance, tuple(_LOOSE.findall(masked)))
    _SCANS[key] = result
    return result


# ------------------------------------------------------------------- bodies

_TOKEN = re.compile(r'[A-Za-z_]\w*|\d[\w.]*|"(?:[^"\\]|\\.)*"|\S', re.S)
_ASSERT = re.compile(r"\b(?:debug_)?assert\w*\s*[!(]|\b(?:panic|unreachable)\s*!")
SKETCH = 16
_DIGESTS: dict[str, tuple] = {}


def _grams(tokens: list[str], k: int = 4) -> frozenset:
    if not tokens:
        return frozenset()
    return frozenset(zlib.crc32(" ".join(tokens[i:i + k]).encode())
                     for i in range(max(1, len(tokens) - k + 1)))


def _sketch(grams: frozenset) -> str:
    hashes = heapq.nsmallest(SKETCH, grams)
    return "".join(f"{h:08x}" for h in sorted(hashes))


@functools.lru_cache(maxsize=None)
def _unhex(s: str) -> frozenset[int]:
    return frozenset(int(s[i:i + 8], 16) for i in range(0, len(s), 8))


def similarity(a: str, b: str) -> float:
    """Estimated overlap of two bodies' distinctive shingles, from their sketches."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    sa, sb = _unhex(a), _unhex(b)
    union = heapq.nsmallest(SKETCH, sa | sb)
    both = sa & sb
    return sum(1 for h in union if h in both) / len(union)


def name_similarity(a: str, b: str) -> float:
    ta, tb = set(a.lower().split("_")) - {""}, set(b.lower().split("_")) - {""}
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


def digest(body: str) -> tuple[dict, frozenset]:
    hit = _DIGESTS.get(body)
    if hit is not None:
        return hit
    # Comments go, strings stay: an assertion message is as much the test as
    # its code, while a reflowed comment or a rustfmt pass is not a change.
    tokens = _TOKEN.findall(mask(body, keep_strings=True))
    info = {
        "sha": hashlib.sha1(" ".join(tokens).encode()).hexdigest()[:16],
        "tokens": len(tokens),
        "lines": body.count("\n") + 1,
        "asserts": len(_ASSERT.findall(mask(body))),
    }
    _DIGESTS[body] = (info, _grams(tokens))
    return _DIGESTS[body]


def sketch_all(records: list[tuple[dict, frozenset]]) -> None:
    """Give every body a sketch of the 4-token shingles that make it itself.

    Tests in one module share most of their text -- the same fixture, the
    same setup calls -- so a sketch of every shingle calls two unrelated
    tests near-identical (measured: half of all tests had a neighbour over
    50% similar). Shingles that recur across many tests are boilerplate and
    are left out; what remains is the setup values and assertions that tell
    one test from another. A body that is nothing but boilerplate keeps all
    of its shingles.
    """
    df = Counter(h for _, grams in records for h in grams)
    common = max(10, len(records) // 100)
    for rec, grams in records:
        distinctive = frozenset(h for h in grams if df[h] <= common) or grams
        rec["sketch"] = _sketch(distinctive)


# ---------------------------------------------------------------------- cfg

_CFG_TOK = re.compile(r'\s*(?:([A-Za-z_]\w*)|("(?:[^"\\]|\\.)*")|(\S))')
# `cargo test` on this Mac with default features. Anything not listed is
# unknown rather than false, and an unknown keeps a test counted as compiled:
# cargo's own --list has the last word whenever cargo runs.
CFG_FLAGS = {"test": True, "debug_assertions": True, "unix": True, "windows": False,
             "miri": False, "doc": False, "doctest": False, "rustfmt": False,
             "clippy": False}
CFG_VALUES = {"target_os": "macos", "target_family": "unix", "target_vendor": "apple",
              "target_arch": "aarch64" if platform.machine() == "arm64" else platform.machine(),
              "target_pointer_width": "64", "target_endian": "little", "target_env": "",
              "panic": "unwind"}


def tri_all(values) -> bool | None:
    values = list(values)
    if any(v is False for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def eval_cfg(pred: str, features: frozenset) -> bool | None:
    toks, pos = [], 0
    while pos < len(pred):
        m = _CFG_TOK.match(pred, pos)
        if not m or m.end() == pos:
            break
        tok = m.group(1) or m.group(2) or m.group(3)
        if tok:
            toks.append(tok)
        pos = m.end()

    def parse(i: int):
        name = toks[i]
        i += 1
        if name in ("all", "any", "not") and i < len(toks) and toks[i] == "(":
            i += 1
            vals = []
            while toks[i] != ")":
                v, i = parse(i)
                vals.append(v)
                if toks[i] == ",":
                    i += 1
            i += 1
            if name == "not":
                return (None if not vals or vals[0] is None else not vals[0]), i
            if name == "all":
                return tri_all(vals), i
            if any(v is True for v in vals):
                return True, i
            return (None if any(v is None for v in vals) else False), i
        if i < len(toks) and toks[i] == "=":
            value = toks[i + 1].strip('"')
            i += 2
            if name == "feature":
                return value in features, i
            known = CFG_VALUES.get(name)
            return (None if known is None else value == known), i
        return CFG_FLAGS.get(name), i

    try:
        return parse(0)[0] if toks else None
    except (IndexError, ValueError):
        return None


TEST_ATTRS = {"test", "rstest", "test_case", "wasm_bindgen_test"}
_LINT_ATTRS = {"doc", "allow", "expect", "warn", "deny", "forbid", "must_use", "inline",
               "track_caller", "cold"}


def is_test_attr(path: str) -> bool:
    return path in TEST_ATTRS or path.endswith(("::test", "::rstest", "::test_case"))


def kept_attr(attr: str) -> bool:
    p = attr_path(attr)
    return not (p in _LINT_ATTRS or p.startswith(("rustfmt::", "clippy::")))


def ignore_state(attrs: list[str], features: frozenset) -> tuple:
    for a in attrs:
        path = attr_path(a)
        if path == "ignore":
            m = re.match(r'#\[\s*ignore\s*=\s*"((?:[^"\\]|\\.)*)"\s*\]$', a)
            return True, (m.group(1) if m else "")
        if path == "cfg_attr":
            parts = split_top(attr_args(a) or "")
            if len(parts) >= 2 and any(attr_path(f"#[{p}]") == "ignore" for p in parts[1:]):
                v = eval_cfg(parts[0], features)
                if v is not False:
                    return (True if v else None), f"cfg_attr({parts[0]})"
    return False, None


# -------------------------------------------------------------------- trees

class WorkTree:
    """A checkout on disk: the working tree, or the copy --selftest mutates."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def read(self, rel: str) -> str | None:
        try:
            return (self.root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

    def read_bytes(self, rel: str) -> bytes | None:
        try:
            return (self.root / rel).read_bytes()
        except OSError:
            return None

    def is_file(self, rel: str) -> bool:
        return (self.root / rel).is_file()

    def listdir(self, rel: str) -> list[str]:
        try:
            return sorted(os.listdir(self.root / rel))
        except OSError:
            return []

    def files(self) -> list[str]:
        out = []
        for top in SCAN_DIRS:
            for dirpath, dirnames, filenames in os.walk(self.root / top):
                dirnames[:] = sorted(d for d in dirnames if d != "target" and not d.startswith("."))
                rel = Path(dirpath).relative_to(self.root).as_posix()
                out.extend(f"{rel}/{f}" for f in filenames)
        return sorted(out)


class GitTree:
    """A commit read straight from the object store; nothing is checked out."""

    def __init__(self, rev: str, repo: Path = REPO):
        self.rev = rev
        listing = git("ls-tree", "-r", "-z", "--name-only", rev, "--", *SCAN_DIRS, "Cargo.toml",
                      repo=repo)
        self.paths = sorted(p for p in listing.split("\0") if p)
        self._set = set(self.paths)
        self._dirs: dict[str, set] = defaultdict(set)
        for p in self.paths:
            parts = p.split("/")
            for i in range(1, len(parts)):
                self._dirs["/".join(parts[:i])].add(parts[i])
        wanted = [p for p in self.paths if p.endswith((".rs", ".toml"))]
        self._blobs = _cat_files(repo, rev, wanted)

    def read(self, rel: str) -> str | None:
        return self._blobs.get(posixpath.normpath(rel))

    def read_bytes(self, rel: str) -> bytes | None:
        return None

    def is_file(self, rel: str) -> bool:
        return posixpath.normpath(rel) in self._set

    def listdir(self, rel: str) -> list[str]:
        return sorted(self._dirs.get(posixpath.normpath(rel), ()))

    def files(self) -> list[str]:
        return list(self.paths)


def _cat_files(repo: Path, rev: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    request = "".join(f"{rev}:{p}\n" for p in paths).encode()
    out = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=request,
                         capture_output=True, env=GIT_ENV, check=True).stdout
    blobs, pos = {}, 0
    for p in paths:
        nl = out.index(b"\n", pos)
        header = out[pos:nl].split()
        pos = nl + 1
        if len(header) < 3 or header[1] != b"blob":
            continue
        size = int(header[2])
        blobs[p] = out[pos:pos + size].decode("utf-8", "replace")
        pos += size + 1
    return blobs


# ------------------------------------------------------------------ targets

@dataclass
class Target:
    package: str
    pkg_dir: str
    kind: str            # lib, bin or test
    name: str
    crate: str           # the prefix of every test id, as cargo names the binary
    root: str
    tested: bool
    ci: bool
    features: frozenset
    selector: list


def _members(tree, manifest: dict) -> list[str]:
    out = []
    for member in manifest.get("workspace", {}).get("members", []):
        member = member.rstrip("/")
        if any(ch in member for ch in "*?["):
            parent, pattern = posixpath.split(member)
            for d in tree.listdir(parent):
                if fnmatch.fnmatch(d, pattern) and tree.is_file(f"{parent}/{d}/Cargo.toml"):
                    out.append(f"{parent}/{d}")
        elif member not in ("", "."):
            out.append(member)
    return out


def discover_targets(tree) -> list[Target]:
    """Every crate cargo would build tests for, read from the manifests.

    CI runs a bare `cargo test --locked` at the root. With a root package and
    no default-members that selects the root package alone, so the workspace
    members' tests never run there; `ci` records which side each target is on.
    """
    text = tree.read("Cargo.toml")
    if text is None:
        return []
    root = tomllib.loads(text)
    workspace = root.get("workspace", {})
    default_members = workspace.get("default-members")
    pkgs = [("", root)] if "package" in root else []
    for d in _members(tree, root):
        t = tree.read(f"{d}/Cargo.toml")
        if t is not None:
            pkgs.append((d, tomllib.loads(t)))
    targets: list[Target] = []
    seen_crates: set[str] = set()
    for d, mf in pkgs:
        pkg = mf["package"]["name"]
        if default_members is not None:
            in_ci = d in [m.rstrip("/") for m in default_members] or (d == "" and "." in default_members)
        else:
            in_ci = d == "" if "package" in root else True
        feats = frozenset(mf.get("features", {}).get("default", []))

        def at(p: str) -> str:
            return posixpath.normpath(posixpath.join(d, p)) if d else posixpath.normpath(p)

        def add(kind, name, path, tested, selector):
            crate = name.replace("-", "_")
            if crate in seen_crates:
                crate = f"{crate}.{kind}"
            seen_crates.add(crate)
            targets.append(Target(pkg, d, kind, name, crate, at(path), tested, in_ci, feats,
                                  ["-p", pkg, *selector]))

        lib = mf.get("lib", {})
        lib_path = lib.get("path", "src/lib.rs")
        if tree.is_file(at(lib_path)):
            add("lib", lib.get("name", pkg.replace("-", "_")), lib_path, lib.get("test", True),
                ["--lib"])
        package = mf.get("package", {})
        bins: dict[str, str] = {}
        if package.get("autobins", True):
            if tree.is_file(at("src/main.rs")):
                bins[pkg] = "src/main.rs"
            for f in tree.listdir(at("src/bin")):
                if f.endswith(".rs"):
                    bins[f[:-3]] = f"src/bin/{f}"
                elif tree.is_file(at(f"src/bin/{f}/main.rs")):
                    bins[f] = f"src/bin/{f}/main.rs"
        explicit = {b["name"]: b for b in mf.get("bin", [])}
        for name, b in explicit.items():
            bins[name] = b.get("path") or bins.get(name) or f"src/bin/{name}.rs"
        for name in sorted(bins):
            add("bin", name, bins[name], explicit.get(name, {}).get("test", True),
                ["--bin", name])
        tests: dict[str, tuple] = {}
        if package.get("autotests", True):
            for f in tree.listdir(at("tests")):
                if f.endswith(".rs"):
                    tests[f[:-3]] = (f"tests/{f}", True)
                elif tree.is_file(at(f"tests/{f}/main.rs")):
                    tests[f] = (f"tests/{f}/main.rs", True)
        for t in mf.get("test", []):
            tests[t["name"]] = (t.get("path", f"tests/{t['name']}.rs"), t.get("test", True))
        for name in sorted(tests):
            path, tested = tests[name]
            add("test", name, path, tested, ["--test", name])
    return targets


def walk(tree, target: Target, get_scan, unresolved: list):
    """Follow `mod` declarations from a crate root; yield each file reached.

    Yields (file, module path, attributes on the way down). A file nothing
    declares is not compiled, whatever tests it holds -- the quiet way a
    dropped `mod tests;` line loses a whole module of them.
    """
    seen = set()
    stack = [(target.root, (), [], True)]
    while stack:
        rel, modpath, chain, mod_rs = stack.pop()
        if rel in seen:
            continue
        seen.add(rel)
        sc = get_scan(rel)
        if sc is None:
            continue
        chain = chain + sc.inner_attrs
        yield rel, modpath, chain
        here = posixpath.dirname(rel)
        for md in sc.mods:
            if md.inline:
                continue
            nested = list(md.mods)
            prefix = [] if mod_rs else [posixpath.splitext(posixpath.basename(rel))[0]]
            path_attr = next((re.match(r'#\[\s*path\s*=\s*"(.*)"\s*\]$', a) for a in md.attrs
                              if attr_path(a) == "path"), None)
            if path_attr:
                base = posixpath.join(here, *(prefix + nested)) if nested else here
                cands = [posixpath.normpath(posixpath.join(base, path_attr.group(1)))]
            else:
                base = posixpath.join(here, *(prefix + nested))
                cands = [posixpath.join(base, f"{md.name}.rs"), posixpath.join(base, md.name, "mod.rs")]
            child = next((c for c in cands if tree.is_file(c)), None)
            if child is None:
                unresolved.append({"file": rel, "line": md.line, "module": md.name,
                                   "crate": target.crate})
                continue
            stack.append((child, modpath + tuple(nested) + (md.name,),
                          chain + md.scope_attrs + md.attrs,
                          child.endswith("/mod.rs") or bool(path_attr)))


# ---------------------------------------------------------------- inventory

@dataclass
class Inventory:
    tests: dict = field(default_factory=dict)
    plain: dict = field(default_factory=lambda: defaultdict(dict))
    cfg_modules: dict = field(default_factory=dict)
    orphans: list = field(default_factory=list)
    orphan_tests: dict = field(default_factory=dict)
    unresolved: list = field(default_factory=list)
    traces: dict = field(default_factory=dict)
    targets: list = field(default_factory=list)
    spans: dict = field(default_factory=dict)
    file_mods: dict = field(default_factory=dict)
    conflicted: list = field(default_factory=list)
    unbalanced: dict = field(default_factory=dict)    # file -> unclosed { ( [, and its test names
    scanner_gaps: list = field(default_factory=list)


def file_module(inv: Inventory, rel: str) -> str:
    """The module path a file is compiled as, without the crate."""
    return inv.file_mods.get(rel, "")


_CONFLICT = re.compile(r"^(?:<{7}|>{7})(?: |$)", re.M)


def inventory(tree) -> Inventory:
    inv = Inventory(targets=discover_targets(tree))
    scans: dict[str, Scan | None] = {}

    def get_scan(rel: str):
        if rel not in scans:
            src = tree.read(rel)
            scans[rel] = None if src is None else scan(src)
            if src is not None and _CONFLICT.search(src):
                inv.conflicted.append(rel)
        return scans[rel]

    reached = set()
    corpus: list[tuple[dict, frozenset]] = []
    for t in inv.targets:
        for rel, modpath, chain in walk(tree, t, get_scan, inv.unresolved):
            reached.add(rel)
            inv.file_mods.setdefault(rel, "::".join(modpath))
            sc = get_scan(rel)
            structural = sorted(fn.name for fn in sc.fns if any(is_test_attr(attr_path(a)) for a in fn.attrs))
            if any(sc.balance):
                inv.unbalanced[rel] = {"balance": list(sc.balance), "tests": sorted(set(sc.loose))}
            elif sorted(sc.loose) != structural and rel not in {g["file"] for g in inv.scanner_gaps}:
                # Two readings of one well-formed file disagree: one of them
                # has a gap, and the ledger should not pretend otherwise.
                inv.scanner_gaps.append({"file": rel, "loose": len(sc.loose), "structural": len(structural)})
            for fn in sc.fns:
                module = "::".join(modpath + fn.mods)
                if not any(is_test_attr(attr_path(a)) for a in fn.attrs):
                    if fn.in_module:
                        inv.plain[(t.crate, module)][fn.name] = rel
                    continue
                tid = "::".join(x for x in (t.crate, module, fn.name) if x)
                info, grams = digest(fn.body)
                cfgs = [a for a in chain + fn.scope_attrs + fn.attrs if attr_path(a) == "cfg"]
                verdicts = [(a, eval_cfg(attr_args(a) or "", t.features)) for a in cfgs]
                compiled = tri_all(v for _, v in verdicts)
                why = None
                if not t.tested:
                    compiled, why = False, f"{t.kind} target {t.name} has test = false"
                elif compiled is False:
                    why = "cfg is false: " + ", ".join(a for a, v in verdicts if v is False)
                elif not fn.in_module:
                    compiled, why = None, "not directly inside a module"
                ignored, reason = ignore_state(fn.attrs, t.features)
                rec = {
                    "name": fn.name,
                    "module": module,
                    "crate": t.crate,
                    "target": f"{t.kind}:{t.name}",
                    "file": rel,
                    "line": fn.line,
                    "attrs": [a for a in fn.attrs if kept_attr(a)],
                    "compiled": compiled,
                    "ignored": ignored,
                    "ci": t.ci,
                    "body": dict(info),
                }
                if why:
                    rec["not_compiled"] = why
                if ignored is not False:
                    rec["ignore_reason"] = reason
                inv.tests[tid] = rec
                inv.spans[tid] = (rel, fn.start, fn.fn_at, fn.end)
                corpus.append((rec["body"], grams))
            for md in sc.mods:
                if any(attr_path(a) == "cfg" and re.search(r"\btest\b", attr_args(a) or "")
                       for a in md.attrs):
                    mid = "::".join(x for x in (t.crate, *modpath, *md.mods, md.name) if x)
                    inv.cfg_modules[mid] = {"file": rel, "line": md.line, "inline": md.inline}
    for mid, m in inv.cfg_modules.items():
        m["tests"] = sum(1 for tid in inv.tests if tid.startswith(mid + "::"))
    for rel in tree.files():
        if not rel.endswith(".rs") or rel in reached:
            continue
        sc = get_scan(rel)
        if sc is None:
            continue
        found = 0
        for fn in sc.fns:
            if any(is_test_attr(attr_path(a)) for a in fn.attrs):
                found += 1
                pseudo = f"orphan:{rel}::" + "::".join(fn.mods + (fn.name,))
                info, grams = digest(fn.body)
                inv.orphan_tests[pseudo] = {"name": fn.name, "file": rel, "line": fn.line,
                                            "body": dict(info)}
                corpus.append((inv.orphan_tests[pseudo]["body"], grams))
        if found:
            inv.orphans.append({"file": rel, "tests": found})
    sketch_all(corpus)
    inv.traces = trace_records(tree)
    return inv


def trace_records(tree) -> dict:
    out = {}
    for name in tree.listdir(TRACE_DIR):
        if not name.endswith(".trace"):
            continue
        rel = f"{TRACE_DIR}/{name}"
        data = tree.read_bytes(rel)
        rec = {"file": rel}
        if data is not None:
            rec.update(bytes=len(data), lines=data.count(b"\n"),
                       sha=hashlib.sha256(data).hexdigest()[:16])
        out[name] = rec
    return out


def strip_crate(tid: str) -> str:
    return tid.split("::", 1)[1] if "::" in tid else tid


# ------------------------------------------------------------------ history

_FN_ADD = re.compile(r'^\+\s*(?:pub(?:\s*\([^)]*\))?\s+)?(?:(?:async|const|unsafe|extern\s+"[^"]*")\s+)*'
                     r"fn\s+(?:r#)?([A-Za-z_]\w*)")
_TEST_LINE = re.compile(r"#\s*\[\s*(?:[\w:]*::)?(?:test|rstest|test_case)\b")


def fork_additions() -> dict:
    """Every `fn` this fork's own commits added, oldest first, in one pass.

    One `git log -p` over the fork's history beats a pickaxe per test by two
    orders of magnitude. With rename detection on, a file that moved shows no
    additions, so the first addition of a name is the commit that wrote it --
    the one whose message says what it was protecting.
    """
    out = git("log", "--reverse", "--no-merges", "-p", "-U3", "--no-color", "--no-ext-diff",
              "-M", "--format=%x01%H%x02%aI%x02%s", f"{MERGE_BASE}..{HISTORY_REV}", "--", "*.rs")
    adds: dict[str, list] = defaultdict(list)
    commit = None
    path = None
    in_hunk = False
    window: deque = deque(maxlen=6)
    for line in out.split("\n"):
        if line.startswith("\x01"):
            h, date, subject = line[1:].split("\x02", 2)
            commit = {"commit": h, "date": date[:10], "subject": subject}
            in_hunk = False
            continue
        if line.startswith("diff --git "):
            path, in_hunk = None, False
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                path = line[6:] if line.startswith("+++ b/") else None
            elif line.startswith("@@"):
                in_hunk = True
                window.clear()
            continue
        if line.startswith("@@"):
            window.clear()
            continue
        if not line or line[0] == "-" or line[0] == "\\":
            continue
        if line[0] == "+" and path:
            m = _FN_ADD.match(line)
            if m:
                evidence = any(_TEST_LINE.search(w) for w in window)
                adds[m.group(1)].append(dict(commit, file=path, test=evidence))
        window.append(line[1:])
    return adds


def _pickaxe(name: str) -> dict | None:
    # Merges are where a conflict resolution could have written one.
    out = git("log", "-m", "--reverse", "--format=%H%x02%aI%x02%s", f"-Sfn {name}",
              f"{MERGE_BASE}..{HISTORY_REV}", "--", "*.rs", check=False)
    for line in out.splitlines():
        if line.count("\x02") == 2:
            h, date, subject = line.split("\x02")
            return {"commit": h, "date": date[:10], "subject": subject}
    return None


def attribute(inv: Inventory, base: Inventory, dirty: set[str]) -> None:
    """Mark each test fork or upstream; give each fork test its commit."""
    base_ids = set(base.tests)
    by_path = {strip_crate(b): b for b in sorted(base_ids)}
    by_name: dict[str, list] = defaultdict(list)
    by_sha: dict[str, list] = defaultdict(list)
    for b in sorted(base_ids):
        r = base.tests[b]
        by_name[r["name"]].append(b)
        if r["body"]["tokens"] >= EXACT_MIN_TOKENS:
            by_sha[r["body"]["sha"]].append(b)
    current = set(inv.tests)
    names = Counter(r["name"] for r in inv.tests.values())
    adds = None
    for tid in sorted(inv.tests):
        rec = inv.tests[tid]
        if tid in base_ids:
            rec["origin"] = "upstream"
            continue
        # Upstream's test under a new path still counts as upstream's: the
        # fork moved it, it did not write it.
        alias = by_path.get(strip_crate(tid))
        if alias is None:
            gone = [b for b in by_name.get(rec["name"], []) if b not in current
                    and similarity(base.tests[b]["body"]["sketch"], rec["body"]["sketch"]) >= SAME_NAME_MIN]
            alias = gone[0] if gone else None
        if alias is None and rec["body"]["tokens"] >= EXACT_MIN_TOKENS:
            alias = next((b for b in by_sha.get(rec["body"]["sha"], []) if b not in current), None)
        if alias is not None:
            rec["origin"] = "upstream"
            rec["upstream_as"] = alias
            continue
        rec["origin"] = "fork"
        if adds is None:
            adds = fork_additions()
        cands = adds.get(rec["name"], [])

        def first(pred):
            return next((c for c in cands if pred(c)), None)

        if names[rec["name"]] > 1:
            pick = (first(lambda c: c["file"] == rec["file"] and c["test"])
                    or first(lambda c: c["file"] == rec["file"]) or first(lambda c: c["test"])
                    or first(lambda c: True))
        else:
            pick = first(lambda c: c["test"]) or first(lambda c: True)
        if pick is None:
            pick = _pickaxe(rec["name"])
        if pick is None:
            rec["added"] = {"commit": None, "date": None,
                            "subject": "uncommitted" if rec["file"] in dirty else "not found in fork history"}
        else:
            rec["added"] = {k: pick[k] for k in ("commit", "date", "subject")}
            if pick.get("file") and pick["file"] != rec["file"]:
                rec["added"]["file"] = pick["file"]
    base_tree_traces = set(base.traces)
    for name, tr in inv.traces.items():
        if name in base_tree_traces:
            tr["origin"] = "upstream"
            continue
        tr["origin"] = "fork"
        out = git("log", "--reverse", "--diff-filter=A", "--format=%H%x02%aI%x02%s",
                  f"{MERGE_BASE}..{HISTORY_REV}", "--", tr["file"], check=False)
        line = next((ln for ln in out.splitlines() if ln.count("\x02") == 2), None)
        if line:
            h, date, subject = line.split("\x02")
            tr["added"] = {"commit": h, "date": date[:10], "subject": subject}
        else:
            tr["added"] = {"commit": None, "date": None,
                           "subject": "uncommitted" if tr["file"] in dirty else "not found in fork history"}


def tree_meta(rev: str | None = None) -> dict:
    """Which tree this is. For the working tree, also what in it is uncommitted."""
    dirty = set()
    if rev is None:
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *SCAN_DIRS,
                     "Cargo.toml", "Cargo.lock")
        fields = status.split("\0")
        i = 0
        while i < len(fields):
            entry = fields[i]
            i += 1
            if len(entry) > 3:
                dirty.add(entry[3:])
                if entry[0] in "RC":
                    i += 1
    at = rev or "HEAD"
    manifest = tomllib.loads(git("show", f"{at}:Cargo.toml") if rev else (REPO / "Cargo.toml").read_text())
    describe = git("describe", "--tags", "--always", *([rev] if rev else ["--dirty"])).strip()
    return {
        "describe": describe,
        "commit": git("rev-parse", f"{at}^{{commit}}").strip(),
        "commit_date": git("show", "-s", "--format=%cI", at).strip(),
        "package_version": manifest.get("package", {}).get("version"),
        "merge_base": MERGE_BASE,
        "upstream_target": UPSTREAM_TARGET,
        "source": "clean export of the commit" if rev else "working tree",
        "dirty": sorted(dirty),
    }


def export_rev(rev: str) -> Path:
    """Check one commit out into a scratch directory, leaving the checkout alone.

    `git archive`, not a worktree or a checkout: other people are working in
    this checkout, and nothing here may move HEAD, the index or a branch. The
    path never changes, because build.rs remembers it; every file is stamped
    with the current time, because tar restores the commit's mtimes and cargo
    would otherwise call an older commit's sources fresh against a newer
    commit's build.
    """
    commit = git("rev-parse", f"{rev}^{{commit}}").strip()
    dest = EXPORTS / "tree"
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", commit],
                             capture_output=True, env=GIT_ENV, check=True).stdout
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")
    now = time.time()
    for dirpath, _, filenames in os.walk(dest):
        for f in filenames:
            os.utime(os.path.join(dirpath, f), (now, now))
    (dest / ".ledger-commit").write_text(commit + "\n")
    return dest


def upstream_exposure() -> dict:
    """What upstream did by v0.8.6 to each file the merge will reconcile."""
    out = git("diff", "--name-status", "-M", MERGE_BASE, UPSTREAM_TARGET, "--", *SCAN_DIRS,
              check=False)
    status = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0]
        if code.startswith("R") and len(parts) > 2:
            status[parts[1]] = f"renamed to {parts[2]}"
        elif code == "D":
            status[parts[1]] = "deleted"
        elif code == "M":
            status[parts[1]] = "modified"
    return status


_UPSTREAM_INV: list = []


def upstream_inventory() -> Inventory | None:
    if not _UPSTREAM_INV:
        try:
            _UPSTREAM_INV.append(inventory(GitTree(UPSTREAM_TARGET)))
        except (RuntimeError, subprocess.CalledProcessError, tomllib.TOMLDecodeError):
            _UPSTREAM_INV.append(None)
    return _UPSTREAM_INV[0]


# -------------------------------------------------------------------- cargo

_RUNNING = re.compile(r"^\s*Running (?:unittests )?(\S+) \(([^)]+)\)\s*$", re.M)
_START = re.compile(r"^test (\S+?)(?: - should panic)? \.\.\. ", re.M)
_STATUS = re.compile(r"(?:^|(?<=\.\.\. ))(ok|FAILED|ignored(?:, [^\n]*)?)[ \t]*$", re.M)
_SUMMARY = re.compile(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; "
                      r"(\d+) measured; (\d+) filtered out; finished in ([\d.]+)s", re.M)
_LISTED = re.compile(r"^(\S+): (?:test|bench)$", re.M)
_REPLAY = re.compile(r"(?:^|(?<=\.\.\. ))(\S+\.trace): (\d+) events, (\d+) requests .*?, (\d+) frame writes, "
                     r"(\d+) violations \((\d+) after divergence\), (\d+) unanswered, (\d+) drifted",
                     re.M)


def cargo(args: list[str], threads: int | None = None) -> tuple[int, str, float]:
    env = dict(os.environ, CARGO_TERM_COLOR="never")
    if CARGO_ROOT != REPO:
        # Its own target dir (see EXPORTS), built the way CI builds: no
        # incremental state, no debuginfo. Neither setting may touch the
        # checkout's target/, where a RUSTFLAGS change would rebuild every
        # crate for everyone sharing it.
        env["CARGO_TARGET_DIR"] = str(EXPORTS / "target")
        env["CARGO_INCREMENTAL"] = "0"
        env["RUSTFLAGS"] = "-C debuginfo=0"
    env.pop("RUST_TEST_THREADS", None)
    if threads is not None:
        env["RUST_TEST_THREADS"] = str(threads)
    started = time.monotonic()
    proc = subprocess.run(["cargo", *args], cwd=CARGO_ROOT, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
    return proc.returncode, proc.stdout.decode("utf-8", "replace"), time.monotonic() - started


def _sections(out: str):
    """Split cargo's merged output into one piece per test binary."""
    marks = list(_RUNNING.finditer(out))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(out)
        stem = re.sub(r"-[0-9a-f]{8,}$", "", posixpath.basename(m.group(2)))
        yield stem, m.group(1), out[m.end():end]


def parse_list(out: str) -> dict[str, set]:
    return {stem: set(_LISTED.findall(text)) for stem, _, text in _sections(out)}


def parse_run(out: str) -> dict:
    """Per-binary results from one `cargo test`, tolerant of stray output.

    Single-threaded, libtest prints `test x ... ` before the test and `ok`
    after it, so anything a test writes straight to the terminal lands in
    between; the status is looked for at the start of a line as well as right
    after the dots. A name with no status at all is the test that was running
    when the binary died.
    """
    bins = {}
    for stem, source, text in _sections(out):
        cut = len(text)
        for marker in ("\nfailures:\n", "\ntest result: "):
            k = text.find(marker)
            if k >= 0:
                cut = min(cut, k)
        starts = list(_START.finditer(text, 0, cut))
        status = {}
        for i, s in enumerate(starts):
            seg_end = starts[i + 1].start() if i + 1 < len(starts) else cut
            st = _STATUS.search(text, s.end(), seg_end)
            if st is None:
                status[s.group(1)] = "crashed"
            else:
                word = st.group(1)
                status[s.group(1)] = ("passed" if word == "ok" else "failed" if word == "FAILED"
                                      else "ignored")
        summary = _SUMMARY.search(text)
        bins[stem] = {"status": status, "complete": summary is not None,
                      "seconds": float(summary.group(6)) if summary else None}
    return bins


def _invocations(inv: Inventory) -> list[tuple[str, list[str]]]:
    """The cargo invocations that cover every tested target.

    The first is CI's own command; the second picks up the workspace members
    CI never runs, so their results are on record too.
    """
    out = [("ci", [])]
    members = sorted({t.package for t in inv.targets if not t.ci and t.tested})
    if members:
        out.append(("members", [a for p in members for a in ("-p", p)]))
    return out


def build(inv: Inventory) -> tuple[bool, str, float]:
    total = 0.0
    for _, pkgs in _invocations(inv):
        code, out, secs = cargo(["test", "--locked", "--no-run", *pkgs])
        total += secs
        if code:
            errors = [ln for ln in out.splitlines() if ln.startswith(("error", "  -->"))]
            return False, "\n".join(errors[:12]) or out[-2000:], total
    return True, "", total


def cargo_list(inv: Inventory) -> tuple[set, set]:
    listed, ignored = set(), set()
    for _, pkgs in _invocations(inv):
        for flag, into in (([], listed), (["--ignored"], ignored)):
            code, out, _ = cargo(["test", "--locked", *pkgs, "--", "--list", *flag])
            if code:
                raise RuntimeError(f"cargo test --list failed:\n{out[-2000:]}")
            for stem, names in parse_list(out).items():
                into.update(f"{stem}::{n}" for n in names)
    return listed, ignored


def run_suite(inv: Inventory, label: str, threads: int | None) -> dict:
    """One full pass over every tested target, recovering from crashes."""
    selectors = {t.crate: t.selector for t in inv.targets}
    status: dict[str, str] = {}
    seconds = 0.0
    crashed = []
    for _, pkgs in _invocations(inv):
        code, out, secs = cargo(["test", "--locked", "--no-fail-fast", *pkgs], threads)
        seconds += secs
        for stem, b in parse_run(out).items():
            for name, st in b["status"].items():
                status[f"{stem}::{name}"] = st
            skip = [n for n, st in b["status"].items() if st == "crashed"]
            complete = b["complete"]
            # A binary that died part-way is run again past the test that took
            # it down, so one abort does not hide every result after it.
            for _ in range(5):
                if complete or not skip or stem not in selectors:
                    break
                crashed.extend(f"{stem}::{n}" for n in skip)
                args = [a for n in skip for a in ("--skip", n)]
                code, again, secs = cargo(["test", "--locked", "--no-fail-fast", *selectors[stem],
                                           "--", "--exact", *args], threads)
                seconds += secs
                b2 = parse_run(again).get(stem, {"status": {}, "complete": False})
                for name, st in b2["status"].items():
                    if name not in skip:
                        status[f"{stem}::{name}"] = st
                complete = b2["complete"]
                skip = skip + [n for n, st in b2["status"].items() if st == "crashed"]
    counts = Counter(status.values())
    return {"label": label, "threads": threads or "default", "status": status,
            "counts": dict(sorted(counts.items())), "crashed": sorted(set(crashed)),
            "seconds": round(seconds, 1)}


def rerun(inv: Inventory, ids: list[str], threads: int | None = 1) -> dict[str, str]:
    """Run just these tests again, exactly, to tell a flake from a failure."""
    selectors = {t.crate: t.selector for t in inv.targets}
    by_crate: dict[str, list] = defaultdict(list)
    for tid in ids:
        crate, _, name = tid.partition("::")
        by_crate[crate].append(name)
    out_status = {}
    for crate, names in by_crate.items():
        if crate not in selectors:
            continue
        _, out, _ = cargo(["test", "--locked", "--no-fail-fast", *selectors[crate], "--", "--exact",
                           *names], threads)
        for stem, b in parse_run(out).items():
            for name, st in b["status"].items():
                out_status[f"{stem}::{name}"] = st
    return out_status


def replay_summary(inv: Inventory) -> dict | None:
    """What the trace replay test said about each trace, from one quiet run.

    `recorded_traces_replay_cleanly` passes just as happily when it replays
    nothing -- a missing directory returns early -- so the ledger asks it, per
    trace, what it saw.
    """
    tid = next((i for i, r in sorted(inv.tests.items())
                if r["name"] == REPLAY_TEST_NAME and r["compiled"] is not False), None)
    if tid is None:
        return None
    selector = next(t.selector for t in inv.targets if t.crate == inv.tests[tid]["crate"])
    _, out, _ = cargo(["test", "--locked", *selector, "--", "--exact", strip_crate(tid),
                       "--nocapture"], threads=1)
    return {"test": tid, "traces": parse_replay(out)}


def parse_replay(out: str) -> dict:
    """The replay test's one line per trace, and whether it diverged."""
    traces = {}
    matches = list(_REPLAY.finditer(out))
    keys = ("events", "requests", "writes", "violations", "after_divergence", "unanswered",
            "drifted")
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(out)
        rec = dict(zip(keys, (int(g) for g in m.groups()[1:])))
        rec["diverged"] = "diverged from the recording:" in out[m.end():end]
        traces[m.group(1)] = rec
    return traces


def verdicts(runs: list[dict]) -> tuple[dict, dict]:
    """One status per test from several serial runs; disagreement is a flake."""
    seen: dict[str, list] = defaultdict(list)
    for r in runs:
        for tid, st in r["status"].items():
            seen[tid].append(st)
    status, flaky = {}, {}
    for tid, sts in seen.items():
        if len(set(sts)) == 1 and len(sts) == len(runs):
            status[tid] = sts[0]
        elif len(set(sts)) == 1:
            # Absent from a run: a crash recovery that never got back to it.
            status[tid] = sts[0] if sts[0] != "passed" else "flaky"
            flaky[tid] = dict(Counter(sts), missing=len(runs) - len(sts))
        else:
            status[tid] = "flaky"
            flaky[tid] = dict(Counter(sts))
    return status, flaky


def record_results(inv: Inventory, serial_runs: int, parallel: bool, replays: int = 2) -> dict:
    note("cargo: building test binaries (the shared target dir's lock may make this wait)")
    ok, err, build_secs = build(inv)
    if not ok:
        return {"compile_error": err, "timing": {"build_seconds": round(build_secs, 1)}}
    note("cargo: listing tests")
    listed, listed_ignored = cargo_list(inv)
    runs = []
    for i in range(serial_runs):
        note(f"cargo: serial run {i + 1}/{serial_runs} (RUST_TEST_THREADS=1)")
        runs.append(run_suite(inv, f"serial-{i + 1}", 1))
    status, flaky = verdicts(runs)
    for tid in listed:
        if tid not in status:
            status[tid] = "not_run"
    # A name a run printed that cargo does not list (a filter's leftovers)
    # is not part of the inventory.
    status = {t: st for t, st in status.items() if t in listed}
    par = None
    if parallel:
        note("cargo: parallel run (default threads, which is how CI actually runs)")
        par = run_suite(inv, "parallel", None)
    note("cargo: trace replay summary")
    replay = [replay_summary(inv) for _ in range(max(1, replays))]
    doc = {
        "schema": SCHEMA,
        "command": "RUST_TEST_THREADS=1 cargo test --locked --no-fail-fast",
        "ci_command": "cargo test --locked",
        # Every test cargo lists has a status, so the keys of `status` are the
        # listing; a listed test no run reached is `not_run`.
        "listed_ignored": sorted(listed_ignored),
        "status": dict(sorted(status.items())),
        "flaky": dict(sorted(flaky.items())),
        "counts": dict(sorted(Counter(status.values()).items())),
        "runs": [{k: r[k] for k in ("label", "threads", "counts", "crashed")} for r in runs],
        "trace_replay": replay[0],
        "timing": {
            "build_seconds": round(build_secs, 1),
            "runs": {r["label"]: r["seconds"] for r in runs + ([par] if par else [])},
        },
    }
    if any(r != replay[0] for r in replay[1:]):
        doc["trace_replay_unstable"] = replay[1:]
    if par is not None:
        differs = {tid: st for tid, st in par["status"].items() if status.get(tid) != st}
        doc["parallel"] = {"counts": par["counts"], "crashed": par["crashed"],
                           "differs": dict(sorted(differs.items()))}
    return doc


# ---------------------------------------------------------------- snapshots

@dataclass
class Snapshot:
    label: str
    tests: dict
    traces: dict
    orphan_tests: dict = field(default_factory=dict)
    orphans: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    cfg_modules: dict = field(default_factory=dict)
    plain: dict | None = None
    conflicted: list = field(default_factory=list)
    unbalanced: dict = field(default_factory=dict)
    scanner_gaps: list = field(default_factory=list)
    listed: set | None = None
    listed_ignored: set | None = None
    status: dict | None = None
    flaky: dict | None = None
    parallel_differs: dict | None = None
    replay: dict | None = None
    compile_error: str | None = None
    meta: dict = field(default_factory=dict)


def snapshot_of(inv: Inventory, label: str, results: dict | None, meta: dict | None = None) -> Snapshot:
    snap = Snapshot(label, inv.tests, inv.traces, inv.orphan_tests, inv.orphans, inv.unresolved,
                    inv.cfg_modules, inv.plain, sorted(set(inv.conflicted)), inv.unbalanced,
                    inv.scanner_gaps, meta=meta or {})
    if results:
        snap.compile_error = results.get("compile_error")
        if "status" in results:
            snap.listed = set(results.get("listed") or results["status"])
            snap.listed_ignored = set(results["listed_ignored"])
            snap.status = results["status"]
            snap.flaky = results.get("flaky", {})
            snap.parallel_differs = results.get("parallel", {}).get("differs")
            snap.replay = (results.get("trace_replay") or {}).get("traces")
    return snap


def split_id(tid: str) -> tuple[str, str, str]:
    """crate, module, name: an id is all three joined with `::`."""
    parts = tid.split("::")
    return parts[0], "::".join(parts[1:-1]), parts[-1]


def load_baseline(d: Path) -> Snapshot:
    doc = json.loads((d / "tests.json").read_text())
    if doc.get("schema") != SCHEMA:
        raise SystemExit(f"{d}: schema {doc.get('schema')}, this ledger reads {SCHEMA}")
    for tid, rec in doc["tests"].items():
        rec["crate"], rec["module"], rec["name"] = split_id(tid)
    snap = Snapshot(d.name, doc["tests"], doc.get("traces", {}), {}, doc.get("orphans", []),
                    doc.get("unresolved_modules", []), doc.get("cfg_test_modules", {}),
                    meta=doc.get("meta", {}))
    res_path = d / "results.json"
    if res_path.is_file():
        res = json.loads(res_path.read_text())
        if "status" in res:
            snap.listed = set(res.get("listed") or res["status"])
            snap.listed_ignored = set(res["listed_ignored"])
            snap.status = res["status"]
            snap.flaky = res.get("flaky", {})
            snap.parallel_differs = res.get("parallel", {}).get("differs")
            snap.replay = (res.get("trace_replay") or {}).get("traces")
    return snap


def baseline_dirs() -> list[Path]:
    found = []
    if BASELINES.is_dir():
        for d in BASELINES.iterdir():
            f = d / "tests.json"
            if f.is_file():
                try:
                    date = json.loads(f.read_text()).get("meta", {}).get("commit_date", "")
                except json.JSONDecodeError:
                    continue
                found.append((date, f.stat().st_mtime, d))
    return [d for *_, d in sorted(found)]


def resolve_baseline(name: str | None) -> Path:
    if name:
        p = Path(name)
        for cand in (p, BASELINES / name):
            if (cand / "tests.json").is_file():
                return cand
        raise SystemExit(f"no baseline at {name} (looked in {BASELINES})")
    dirs = baseline_dirs()
    if not dirs:
        raise SystemExit("no baseline recorded yet: run ledger.py --baseline first")
    return dirs[-1]


# ----------------------------------------------------------------- retired

_PLACEHOLDER = re.compile(r"^\s*(tmp|temp|temporar(y|ily)|todo|wip|fixme|later|tbd|n/?a|"
                          r"flaky|broken|fix later|disabled?)\b", re.I)


def load_retired(path: Path) -> tuple[dict, list]:
    """retired.toml's [[retired]] and [[moved]] tables, and what is wrong with it."""
    if not path.is_file():
        return {"retired": [], "moved": []}, []
    try:
        doc = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        return {"retired": [], "moved": []}, [f"{path.name} does not parse: {e}"]
    errors = []
    out = {}
    for key in ("retired", "moved"):
        entries = doc.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            errors.append(f"{path.name}: `{key}` must be an array of tables ([[{key}]])")
            entries = []
        out[key] = entries
    unknown = sorted(set(doc) - {"retired", "moved"})
    if unknown:
        errors.append(f"{path.name}: unknown table(s) {', '.join(unknown)}; only [[retired]] and "
                      "[[moved]] mean anything here")
    return out, errors


def _reason_problem(reason: str) -> str | None:
    if len(reason.strip()) < 25 or _PLACEHOLDER.match(reason):
        return (f"reason {reason!r} does not say what changed; write why the behaviour it "
                "pinned no longer needs this test")
    return None


# --------------------------------------------------------------- comparing

@dataclass
class Finding:
    level: str           # FAIL, REVIEW or INFO
    code: str
    subject: str
    lines: list

    def as_dict(self):
        return {"level": self.level, "code": self.code, "subject": self.subject,
                "lines": self.lines}


def _state(snap: Snapshot, tid: str) -> tuple[str, str | None]:
    rec = snap.tests[tid]
    if rec.get("compiled") is False:
        return "uncompiled", rec.get("not_compiled", "not compiled")
    if snap.listed is not None and tid not in snap.listed:
        return "uncompiled", "cargo does not list it, so it was not compiled as a test"
    if rec.get("ignored") or (snap.listed_ignored and tid in snap.listed_ignored):
        reason = rec.get("ignore_reason")
        return "ignored", f"#[ignore{' = ' + json.dumps(reason) if reason else ''}]"
    return "active", None


def _where(rec: dict) -> str:
    return f"{rec['file']}:{rec['line']}"


def _added(rec: dict) -> str:
    a = rec.get("added") or {}
    if not a.get("commit"):
        return f"added  ({a.get('subject', 'unknown')})"
    moved = f", first written in {a['file']}" if a.get("file") else ""
    return f"added  {a['commit'][:9]} {a['date']} \"{a['subject']}\"{moved}"


def _retired_ok(entry: dict, cur: Snapshot, harness_root: Path) -> list[str]:
    """Why an entry does not hold up, or nothing when it does."""
    problems = []
    for key in ("test", "reason", "replacement"):
        if not str(entry.get(key, "")).strip():
            problems.append(f"needs a non-empty `{key}`")
    reason = str(entry.get("reason", ""))
    if reason and _reason_problem(reason):
        problems.append(_reason_problem(reason))
    repl = str(entry.get("replacement", "")).strip()
    if repl and repl.lower() != "none":
        if repl.startswith(("harness:", "harness/")):
            name = repl.split(":", 1)[1] if repl.startswith("harness:") else repl[len("harness/"):]
            hdir = name.split("/", 1)[0]
            if not (harness_root / hdir).is_dir():
                problems.append(f"replacement {repl}: there is no harness/{hdir}/")
        else:
            ids = [repl] if repl in cur.tests else [t for t in cur.tests if t.endswith("::" + repl)]
            if len(ids) != 1:
                problems.append(f"replacement {repl} is not a test in this tree"
                                + (f" ({len(ids)} match)" if ids else ""))
            else:
                state, why = _state(cur, ids[0])
                if state != "active":
                    problems.append(f"replacement {ids[0]} is {state}: {why}")
                elif cur.status and cur.status.get(ids[0]) in ("failed", "crashed", "flaky"):
                    problems.append(f"replacement {ids[0]} is {cur.status[ids[0]]}")
    return problems


def compare(base: Snapshot, cur: Snapshot, ledger: dict, ledger_errors: list,
            upstream: Inventory | None, harness_root: Path = REPO / "harness") -> list[Finding]:
    F: list[Finding] = []
    for err in ledger_errors:
        F.append(Finding("FAIL", "retired-unreadable", "retired.toml", [err]))
    retired = ledger.get("retired", [])
    # [[moved]] says a whole module moved: every baseline test under `from`
    # is followed to the same name under `to`, however much its body changed.
    # For the restructure that would otherwise need one entry per test.
    moves = []
    for i, mv in enumerate(ledger.get("moved", [])):
        problems = [f"needs a non-empty `{k}`" for k in ("from", "to", "reason")
                    if not str(mv.get(k, "")).strip()]
        if not problems and _reason_problem(str(mv["reason"])):
            problems.append(_reason_problem(str(mv["reason"])))
        if problems:
            F.append(Finding("FAIL", "retired-invalid", f"[[moved]] {mv.get('from')}",
                             [f"  - {p}" for p in problems]))
        else:
            moves.append((i, str(mv["from"]).strip(), str(mv["to"]).strip()))
    used_moves: set[int] = set()
    if cur.conflicted:
        F.append(Finding("FAIL", "unresolved-conflict", "", [
            f"{len(cur.conflicted)} file(s) still hold conflict markers; their tests are read as "
            "both sides at once, so treat every finding in them as provisional:",
            *cur.conflicted]))
    for rel, u in sorted(cur.unbalanced.items()):
        b = u["balance"]
        F.append(Finding("FAIL", "unbalanced-delimiters", rel, [
            "does not parse: " + ", ".join(f"{n} unclosed {d}" if n > 0 else f"{-n} extra {c}"
                                          for n, d, c in zip(b, "{([", "})]") if n),
            "merge debris? Everything after the break is invisible to the scan; its "
            f"{len(u['tests'])} test name(s) are still read loosely, so a test in it is reported "
            "unreadable rather than missing"]))
    for g in cur.scanner_gaps:
        F.append(Finding("REVIEW", "scanner-gap", g["file"], [
            f"the structural scan finds {g['structural']} test(s) and the attribute scan "
            f"{g['loose']}; the ledger's count for this file may be wrong"]))
    if cur.compile_error:
        F.append(Finding("FAIL", "does-not-compile", "", ["cargo test --no-run failed; results "
                         "were not compared, only the source inventory:", *cur.compile_error.splitlines()]))
    retired_by: dict[str, dict] = {}
    for e in retired:
        if isinstance(e, dict) and e.get("test"):
            retired_by[str(e["test"]).strip()] = e
    used_entries: set[str] = set()
    up_ids = set(upstream.tests) if upstream else set()
    up_paths = {strip_crate(t) for t in up_ids}
    up_names = {r["name"] for r in upstream.tests.values()} if upstream else set()

    def arrived_upstream(tid: str) -> bool:
        return tid in up_ids or strip_crate(tid) in up_paths

    base_ids, cur_ids = set(base.tests), set(cur.tests)
    fresh = sorted(cur_ids - base_ids)
    claimed: set[str] = set()
    mapping: dict[str, str] = {}      # current id -> baseline id
    for tid in sorted(base_ids & cur_ids):
        mapping[tid] = tid

    def loss(bid: str, kind: str, detail: list[str]):
        rec = base.tests[bid]
        fork = rec.get("origin") == "fork"
        entry = retired_by.get(bid)
        if entry is not None:
            used_entries.add(bid)
            problems = _retired_ok(entry, cur, harness_root)
            if problems:
                F.append(Finding("FAIL", "retired-invalid", bid, [
                    f"{kind}; retired.toml has an entry, but it does not hold up:",
                    *[f"  - {p}" for p in problems], f"was    {_where(rec)}",
                    *([_added(rec)] if fork else [])]))
            else:
                repl = str(entry["replacement"]).strip()
                level = "REVIEW" if repl.lower() == "none" else "INFO"
                F.append(Finding(level, "retired", bid, [
                    f"{kind}; retired: {entry['reason'].strip()}",
                    f"replacement {repl}" + (" -- nothing replaces it; reviewer, agree that "
                                             "nothing needs to" if level == "REVIEW" else ""),
                    *([_added(rec)] if fork else [])]))
            return
        bstate, bwhy = _state(base, bid)
        if bstate != "active":
            detail = [*detail, f"(it was {bstate} in the baseline too: {bwhy})"]
        if fork:
            F.append(Finding("FAIL", kind.split(":")[0].replace(" ", "-"), bid,
                             [kind, f"was    {_where(rec)} ({rec['target']})", _added(rec), *detail]))
        else:
            if upstream and not arrived_upstream(bid) and rec["name"] not in up_names:
                F.append(Finding("INFO", "upstream-dropped", bid, [
                    f"upstream test {kind.split(':')[0]}; upstream {UPSTREAM_TARGET} has no test "
                    "by that name either", f"was    {_where(rec)}"]))
            else:
                F.append(Finding("REVIEW", "upstream-" + kind.split(":")[0].replace(" ", "-"), bid,
                                 [f"upstream test {kind}", f"was    {_where(rec)}", *detail]))

    def present(bid: str, cid: str):
        """The baseline test is in this tree as cid; is it still doing its job?"""
        brec, crec = base.tests[bid], cur.tests[cid]
        bstate, _ = _state(base, bid)
        cstate, why = _state(cur, cid)
        if cstate != "active" and bstate == "active":
            word = "newly ignored" if cstate == "ignored" else "no longer compiled"
            loss(bid, f"{word}: {why}", [] if cid == bid else [f"now    {cid}"])
            return
        if brec.get("ci") and not crec.get("ci") and cstate == "active":
            F.append(Finding("REVIEW", "left-ci", bid, [
                f"no longer run by CI's `cargo test --locked`: it moved to {crec['target']}"]))
        if brec.get("origin") == "fork":
            b, c = brec["body"], crec["body"]
            if c["asserts"] < b["asserts"]:
                F.append(Finding("REVIEW", "asserts-dropped", bid, [
                    f"assertions in its body went from {b['asserts']} to {c['asserts']}"
                    f" (body {similarity(b['sketch'], c['sketch']):.0%} similar to the baseline's)",
                    f"now    {_where(crec)}", _added(brec)]))

    missing = sorted(base_ids - cur_ids)
    by_name: dict[str, list] = defaultdict(list)
    by_path: dict[str, list] = defaultdict(list)
    by_sha: dict[str, list] = defaultdict(list)
    for cid in fresh:
        r = cur.tests[cid]
        by_name[r["name"]].append(cid)
        by_path[strip_crate(cid)].append(cid)
        if r["body"]["tokens"] >= EXACT_MIN_TOKENS:
            by_sha[r["body"]["sha"]].append(cid)
    moved = []
    for bid in missing:
        brec = base.tests[bid]
        bsk = brec["body"]["sketch"]
        match, how = None, None
        move_note = None
        # The cascade, most certain first: a person said the module moved;
        # the crate was renamed; the test moved module with its name; it was
        # renamed with its body intact.
        for i, src, dst in moves:
            if bid.startswith(src):
                cand = dst + bid[len(src):]
                if cand in cur.tests and cand not in claimed and cand not in base_ids:
                    match, how = cand, f"moved per retired.toml [[moved]] {src} -> {dst}"
                    used_moves.add(i)
                    break
                move_note = f"retired.toml moves it to {cand}, which is not a new test in this tree"
        for cid in ([] if match else by_path.get(strip_crate(bid), [])):
            if cid not in claimed:
                match, how = cid, "crate renamed"
                break
        if match is None:
            best = None
            for cid in by_name.get(brec["name"], []):
                if cid in claimed:
                    continue
                crec = cur.tests[cid]
                sim = 1.0 if crec["body"]["sha"] == brec["body"]["sha"] else similarity(bsk, crec["body"]["sketch"])
                floor = (SAME_NAME_UPSTREAM_MIN if brec.get("origin") == "fork" and arrived_upstream(cid)
                         else SAME_NAME_MIN)
                if sim >= floor and (best is None or sim > best[0]):
                    best = (sim, cid)
            if best:
                match, how = best[1], ("moved" if best[0] == 1.0 else f"moved, body {best[0]:.0%} similar")
        if match is None and brec["body"]["tokens"] >= EXACT_MIN_TOKENS:
            for cid in by_sha.get(brec["body"]["sha"], []):
                if cid not in claimed:
                    match, how = cid, "renamed, body unchanged"
                    break
        if match is not None:
            claimed.add(match)
            mapping[match] = bid
            moved.append((bid, match, how))
            present(bid, match)
            continue
        # Gone. Say as precisely as possible how.
        crate, module = brec["crate"], brec["module"]
        detail_head = [move_note] if move_note else []
        plain = (cur.plain or {}).get((crate, module), {})
        orphan = next((o for o in cur.orphan_tests.values()
                       if o["name"] == brec["name"] and o["file"] == brec["file"]), None)
        detail = list(detail_head)
        broken = cur.unbalanced.get(brec["file"])
        if broken is not None and brec["name"] in broken["tests"]:
            kind = (f"unreadable: {brec['file']} does not parse (unbalanced delimiters), so this "
                    "test cannot be followed; its #[test] is still in the file")
        elif brec["name"] in plain:
            kind = "lost its #[test]: the function is still there, but libtest no longer runs it"
            detail.append(f"now    {plain[brec['name']]} (plain fn)")
        elif orphan is not None:
            kind = (f"no longer compiled: {orphan['file']} is not declared as a module by "
                    "anything (a `mod` line went missing)")
        else:
            kind = "missing: no test by this name or with this body is left in the tree"
            scored = []
            for cid in fresh:
                if cid in claimed:
                    continue
                crec = cur.tests[cid]
                bs = similarity(bsk, crec["body"]["sketch"])
                ns = name_similarity(brec["name"], crec["name"])
                if bs >= RENAME_MIN or (ns >= 0.6 and bs >= 0.2):
                    scored.append((0.7 * bs + 0.3 * ns, bs, cid))
            if scored:
                _, bs, cid = max(scored)
                kind = "missing: probably renamed, but not recognisably the same test"
                detail.append(f"nearest {cid} (body {bs:.0%} similar)")
                if bs < 1.0:
                    detail.append("a rename that changed the body needs a retired.toml entry naming "
                                  "the new test as its replacement")
            same = [c for c in by_name.get(brec["name"], []) if c not in claimed]
            if same and not scored:
                c = max(same, key=lambda c: similarity(bsk, cur.tests[c]["body"]["sketch"]))
                kind = "missing: a test by this name exists elsewhere, but its body is not this one's"
                detail.append(f"nearest {c} (body {similarity(bsk, cur.tests[c]['body']['sketch']):.0%} "
                              "similar); if it is this test rewritten, retire this id with it as the "
                              "replacement, or add a [[moved]] rule")
            if upstream and arrived_upstream(bid):
                detail.append(f"upstream {UPSTREAM_TARGET} has a test at this path")
        loss(bid, kind, detail)

    for bid in sorted(base_ids & cur_ids):
        present(bid, bid)

    # Results: what cargo made of each test, against what it made of it then.
    if cur.status is not None:
        for cid in sorted(cur.status):
            st = cur.status[cid]
            bid = mapping.get(cid, cid)
            was = base.status.get(bid) if base.status is not None else None
            rec = cur.tests.get(cid) or base.tests.get(bid) or {}
            fork = (base.tests.get(bid) or {}).get("origin") == "fork"
            where = [f"at     {_where(rec)}"] if rec.get("file") else []
            origin = [_added(base.tests[bid])] if fork else []
            if st in ("failed", "crashed"):
                if was in ("failed", "crashed"):
                    F.append(Finding("REVIEW", "still-failing", cid, [f"{st}, as it was in the baseline", *where]))
                elif was == "flaky":
                    F.append(Finding("REVIEW", "known-flaky", cid, [f"{st} this time; flaky in the baseline", *where]))
                else:
                    what = "new test fails" if bid not in base.tests else f"newly {st} (was {was or 'not run'})"
                    F.append(Finding("FAIL", "newly-failing", cid, [what, *where, *origin]))
            elif st == "flaky":
                tally = (cur.flaky or {}).get(cid, {})
                if was == "flaky":
                    F.append(Finding("REVIEW", "known-flaky", cid, [f"flaky again: {tally}", *where]))
                else:
                    F.append(Finding("FAIL", "newly-flaky", cid, [f"flaky: {tally} (was {was or 'new'})",
                                                               *where, *origin]))
            elif st == "not_run":
                F.append(Finding("FAIL", "did-not-run", cid, ["cargo lists it but no run reached it "
                                                             "(a crash earlier in its binary?)", *where]))
            elif st == "passed" and was in ("failed", "crashed", "flaky"):
                F.append(Finding("INFO", "now-passing", cid, [f"passes now; was {was}"]))
        for cid, st in sorted((cur.parallel_differs or {}).items()):
            bpar = (base.parallel_differs or {}).get(mapping.get(cid, cid))
            if st in ("failed", "crashed") and bpar != st:
                F.append(Finding("FAIL", "fails-in-parallel", cid, [
                    f"{st} under CI's default parallelism, though it passes on one thread"]))
        listed_only = sorted((cur.listed or set()) - cur_ids)
        if listed_only:
            F.append(Finding("REVIEW", "unscanned-tests", "", [
                f"cargo lists {len(listed_only)} test(s) the source scan did not find (macro-made, "
                "or the scanner missed them); the ledger cannot guard what it cannot see:",
                *listed_only[:10]]))

    # Traces: each one is a recorded bug the replay test re-checks.
    for name in sorted(set(base.traces) - set(cur.traces)):
        tr = base.traces[name]
        key = f"trace:{name}"
        entry = retired_by.get(key)
        if entry is not None:
            used_entries.add(key)
            problems = _retired_ok(entry, cur, harness_root)
            F.append(Finding("FAIL" if problems else "INFO", "retired-invalid" if problems else "retired",
                             key, ["trace removed", *[f"  - {p}" for p in problems]]))
        elif tr.get("origin") == "fork":
            a = tr.get("added") or {}
            F.append(Finding("FAIL", "trace-missing", key, [
                f"{tr['file']} is gone; recorded_traces_replay_cleanly no longer replays it",
                f"added  {str(a.get('commit'))[:9]} {a.get('date')} \"{a.get('subject')}\""]))
        else:
            F.append(Finding("REVIEW", "trace-missing", key, [f"{tr['file']} is gone"]))
    for name in sorted(set(base.traces) & set(cur.traces)):
        b, c = base.traces[name], cur.traces[name]
        if b.get("sha") and c.get("sha") and b["sha"] != c["sha"]:
            F.append(Finding("REVIEW", "trace-changed", f"trace:{name}", [
                f"content changed: {b.get('lines')} -> {c.get('lines')} lines; re-recorded?"]))
    for name in sorted(set(cur.traces) - set(base.traces)):
        F.append(Finding("INFO", "trace-new", f"trace:{name}", [f"{cur.traces[name]['file']} is new"]))
    if cur.status is not None and cur.traces:
        if cur.replay is None:
            F.append(Finding("FAIL", "trace-not-replayed", "", [
                f"no {REPLAY_TEST_NAME} output to read: the replay test is gone or printed nothing, "
                "so no trace is known to have been replayed"]))
        else:
            for name in sorted(cur.traces):
                if name not in cur.replay:
                    F.append(Finding("FAIL", "trace-not-replayed", f"trace:{name}", [
                        f"{cur.traces[name]['file']} is in the directory but {REPLAY_TEST_NAME} "
                        "did not report replaying it"]))
                elif base.replay and name in base.replay and base.replay[name] != cur.replay[name]:
                    was, now = base.replay[name], cur.replay[name]
                    diff = ", ".join(f"{k} {was.get(k)} -> {now.get(k)}" for k in sorted(now)
                                     if was.get(k) != now.get(k))
                    F.append(Finding("REVIEW", "replay-changed", f"trace:{name}", [f"replay summary: {diff}"]))

    # The tree itself: modules nothing declares, declarations nothing backs.
    base_orphans = {o["file"] for o in base.orphans}
    for o in cur.orphans:
        if o["file"] not in base_orphans:
            F.append(Finding("REVIEW", "orphan-file", o["file"], [
                f"holds {o['tests']} test(s) but no crate declares it as a module, so none of them "
                "compile"]))
    base_unresolved = {(u["file"], u["module"]) for u in base.unresolved}
    for u in cur.unresolved:
        if (u["file"], u["module"]) not in base_unresolved:
            F.append(Finding("REVIEW", "unresolved-module", f"{u['file']}:{u['line']}", [
                f"`mod {u['module']};` names a file that does not exist"]))
    for mid in sorted(set(base.cfg_modules) - set(cur.cfg_modules)):
        m = base.cfg_modules[mid]
        if m.get("tests", 0) == 0:
            F.append(Finding("REVIEW", "test-module-gone", mid, [
                f"#[cfg(test)] module with no tests of its own (test support?) is gone; was "
                f"{m['file']}:{m['line']}"]))

    for i, src, dst in moves:
        if i not in used_moves:
            F.append(Finding("REVIEW", "retired-unmatched", f"[[moved]] {src}", [
                f"follows nothing: no missing baseline test under {src} has a new twin under {dst}"]))

    # retired.toml entries that excuse nothing.
    for key, entry in sorted(retired_by.items()):
        if key in used_entries:
            continue
        if key in cur.tests and _state(cur, key)[0] == "active":
            F.append(Finding("REVIEW", "retired-stale", key, [
                "retired.toml retires a test that is still here and active; drop the entry"]))
        elif key not in base.tests and key.removeprefix("trace:") not in base.traces:
            F.append(Finding("REVIEW", "retired-unmatched", key, [
                "retired.toml names something the baseline never had (typo? the id is crate::path)"]))

    if moved:
        lines = [f"{b} -> {c} ({how})" for b, c, how in moved]
        F.append(Finding("INFO", "moved", "", [f"{len(moved)} test(s) moved or renamed and were "
                                               "followed:", *lines]))
    new = [cid for cid in fresh if cid not in claimed]
    if new:
        from_up = [c for c in new if arrived_upstream(c)]
        mine = [c for c in new if not arrived_upstream(c)]
        lines = []
        if from_up:
            lines.append(f"{len(from_up)} arrived with upstream {UPSTREAM_TARGET}")
        if mine:
            lines.append(f"{len(mine)} new in this tree:")
            lines.extend(mine)
        F.append(Finding("INFO", "new-tests", "", [f"{len(new)} test(s) not in the baseline", *lines]))
        if from_up:
            F.append(Finding("INFO", "new-upstream-tests", "", from_up))
    return F


# ---------------------------------------------------------------- printing

_ORDER = {"FAIL": 0, "REVIEW": 1, "INFO": 2}


def print_findings(F: list[Finding], verbose: bool, out=sys.stdout) -> None:
    for f in sorted(F, key=lambda f: (_ORDER[f.level], f.code, f.subject)):
        if f.code == "new-upstream-tests" and not verbose:
            continue
        lines = f.lines
        if not verbose and f.level == "INFO" and len(lines) > 12:
            lines = lines[:11] + [f"... and {len(lines) - 11} more (--verbose)"]
        head = f"{f.level:<6} {f.code}"
        if f.subject:
            head += f"  {f.subject}"
        print(head, file=out)
        for ln in lines:
            print(f"         {ln}", file=out)


RETIRE_HINT = """\
To retire a fork test honestly, add to harness/test-ledger/retired.toml:

  [[retired]]
  test = "<the id above>"
  reason = "<what changed so that the behaviour it pinned no longer needs it>"
  replacement = "<test id that now covers it, harness:<name>, or none>"
"""


def summarize(snap: Snapshot, base: Snapshot | None = None) -> list[str]:
    ignored = sum(1 for r in snap.tests.values() if r.get("ignored"))
    if base is None:
        origins = Counter(r.get("origin", "?") for r in snap.tests.values())
        split = f"{origins.get('fork', 0)} fork, {origins.get('upstream', 0)} upstream"
    else:
        # A checked tree is not attributed; say how it lines up with the baseline.
        kept = sum(1 for t in snap.tests if t in base.tests)
        split = f"{kept} at their baseline ids, {len(snap.tests) - kept} not"
    lines = [f"source    {len(snap.tests)} tests: {split}; {ignored} ignored; {len(snap.traces)} traces"]
    if snap.status is not None:
        c = Counter(snap.status.values())
        lines.append(f"cargo     {len(snap.listed or ())} listed; " +
                     ", ".join(f"{v} {k}" for k, v in sorted(c.items())))
    return lines


# ------------------------------------------------------------------ commands

def build_tests_doc(meta: dict, inv: Inventory, exposure: dict, base_files: set) -> dict:
    by_module: dict[str, Counter] = defaultdict(Counter)
    by_file: dict[str, Counter] = defaultdict(Counter)
    for tid, r in inv.tests.items():
        for bucket in (by_module["::".join(x for x in (r["crate"], r["module"]) if x)], by_file[r["file"]]):
            bucket["total"] += 1
            bucket[r.get("origin", "unknown")] += 1
            if r.get("ignored"):
                bucket["ignored"] += 1
            if r.get("compiled") is False:
                bucket["not_compiled"] += 1
    files = {}
    for f, c in by_file.items():
        entry = dict(sorted(c.items()))
        entry[f"upstream_{UPSTREAM_TARGET}"] = exposure.get(f, "unchanged" if f in base_files else "fork-only")
        files[f] = entry
    origins = Counter(r.get("origin") for r in inv.tests.values())
    totals = {
        "tests": len(inv.tests),
        "fork": origins.get("fork", 0),
        "upstream": origins.get("upstream", 0),
        "ignored": sum(1 for r in inv.tests.values() if r.get("ignored")),
        "not_compiled": sum(1 for r in inv.tests.values() if r.get("compiled") is False),
        "run_by_ci": sum(1 for r in inv.tests.values() if r.get("ci") and r.get("compiled") is not False),
        "cfg_test_modules": len(inv.cfg_modules),
        "traces": len(inv.traces),
        "fork_traces": sum(1 for t in inv.traces.values() if t.get("origin") == "fork"),
        "orphan_files": len(inv.orphans),
    }
    exposed = Counter()
    for r in inv.tests.values():
        if r.get("origin") == "fork":
            exposed[files[r["file"]][f"upstream_{UPSTREAM_TARGET}"].split(" ")[0]] += 1
    totals[f"fork_tests_by_upstream_{UPSTREAM_TARGET}_file_status"] = dict(sorted(exposed.items()))
    return {
        "schema": SCHEMA,
        "meta": meta,
        "totals": totals,
        "counts": {"by_module": {k: dict(sorted(v.items())) for k, v in sorted(by_module.items())},
                   "by_file": dict(sorted(files.items()))},
        "tests": {tid: {k: v for k, v in r.items() if k not in ("crate", "module", "name")}
                  for tid, r in sorted(inv.tests.items())},
        "traces": dict(sorted(inv.traces.items())),
        "cfg_test_modules": dict(sorted(inv.cfg_modules.items())),
        "orphans": sorted(inv.orphans, key=lambda o: o["file"]),
        "unresolved_modules": sorted(inv.unresolved, key=lambda u: (u["file"], u["line"])),
    }


def render(obj, depth: int = 0) -> str:
    """JSON with sorted keys, one record per line.

    The top two levels are spread out; below that anything short enough sits
    on one line. A test is then one line of tests.json, so the diff between
    two baselines reads as a list of tests that changed, not a scatter of
    fields.
    """
    flat = json.dumps(obj, sort_keys=True, ensure_ascii=False)
    if not isinstance(obj, (dict, list)) or not obj or (depth >= 2 and len(flat) <= 800):
        return flat
    pad = " " * (depth + 1)
    if isinstance(obj, dict):
        body = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {render(obj[k], depth + 1)}" for k in sorted(obj)]
        return "{\n" + ",\n".join(body) + "\n" + " " * depth + "}"
    body = [f"{pad}{render(v, depth + 1)}" for v in obj]
    return "[\n" + ",\n".join(body) + "\n" + " " * depth + "]"


def dump(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(render(doc) + "\n")
    tmp.replace(path)


def current_inventory(root: Path, attribute_history: bool, rev: str | None = None) -> tuple[Inventory, dict]:
    inv = inventory(WorkTree(root))
    if rev is not None:
        meta = tree_meta(rev)
    elif root == REPO:
        meta = tree_meta()
    else:
        meta = {"describe": f"copy at {root}", "dirty": []}
    if attribute_history:
        base = inventory(GitTree(MERGE_BASE))
        attribute(inv, base, set(meta.get("dirty", [])))
    return inv, meta


_EXPORT_LOCK: list = []


def _use_rev(rev: str | None) -> Path:
    """Point cargo and the history at a clean export of rev, if one was asked for."""
    global CARGO_ROOT, HISTORY_REV
    if rev is None:
        return REPO
    # There is one export directory; a second ledger run waits for the first.
    import fcntl
    EXPORTS.mkdir(parents=True, exist_ok=True)
    lock = open(EXPORTS / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        note("waiting for another ledger run that is using the export directory")
        fcntl.flock(lock, fcntl.LOCK_EX)
    _EXPORT_LOCK.append(lock)
    root = export_rev(rev)
    CARGO_ROOT, HISTORY_REV = root, rev
    note(f"exported {rev} to {root}")
    return root


def cmd_baseline(args) -> int:
    started = time.monotonic()
    root = _use_rev(args.rev)
    inv, meta = current_inventory(root, attribute_history=True, rev=args.rev)
    label = args.label or meta["describe"]
    print(f"test-ledger --baseline {label}")
    print(f"tree      {meta['describe']} (rift-wm {meta['package_version']}), {meta['source']}"
          + (f", uncommitted: {', '.join(meta['dirty'][:6])}" if meta["dirty"] else ""))
    if meta["dirty"]:
        note("note: the inventory includes uncommitted files; --rev HEAD records the commit alone")
    base_files = set(GitTree(MERGE_BASE).files())
    doc = build_tests_doc(meta, inv, upstream_exposure(), base_files)
    results = None
    if not args.static:
        results = record_results(inv, args.runs, parallel=True)
        if results.get("compile_error"):
            print("cargo test does not compile; a baseline needs a tree that does:\n"
                  + results["compile_error"])
            return 2
    snap = snapshot_of(inv, label, results, meta)
    for ln in summarize(snap):
        print(ln)
    # A new baseline must not launder a loss: whatever the newest existing
    # baseline would fail on, this one refuses to forget without --force.
    previous = [d for d in baseline_dirs() if d.name != label]
    if previous and not args.force:
        prev = load_baseline(previous[-1])
        ledger, errors = load_retired(Path(args.retired))
        F = compare(prev, snap, ledger, errors, upstream_inventory())
        fails = [f for f in F if f.level == "FAIL"]
        if fails:
            print(f"\nrefusing to record: against {prev.label} this tree has {len(fails)} unexplained "
                  "loss(es) or failure(s). Explain them in retired.toml, or pass --force:\n")
            print_findings(fails, args.verbose)
            return 1
    out = BASELINES / label
    dump(out / "tests.json", doc)
    if results is not None:
        results["meta"] = {k: meta[k] for k in ("describe", "commit")}
        results["timing"]["total_seconds"] = round(time.monotonic() - started, 1)
        dump(out / "results.json", results)
    t = doc["totals"]
    print(f"recorded  {out.relative_to(REPO)}/ ({t['tests']} tests, {t['fork']} fork, "
          f"{t['upstream']} upstream, {t['traces']} traces) in {time.monotonic() - started:.0f}s")
    if results and results.get("flaky"):
        print(f"flaky     {len(results['flaky'])}: " + ", ".join(sorted(results["flaky"])))
    if results and results.get("parallel", {}).get("differs"):
        print(f"parallel  {len(results['parallel']['differs'])} test(s) differ under default threads")
    return 0


def check_snapshot(root: Path, static: bool, results_path: str | None,
                   rev: str | None = None) -> Snapshot:
    inv, meta = current_inventory(root, attribute_history=False, rev=rev)
    results = None
    if results_path:
        results = json.loads(Path(results_path).read_text())
    elif not static:
        try:
            results = record_results(inv, serial_runs=1, parallel=True, replays=1)
        except RuntimeError as e:
            results = {"compile_error": str(e)}
        if results.get("status"):
            suspects = sorted(t for t, s in results["status"].items() if s in ("failed", "crashed"))
            if suspects:
                # One failure on one run is not yet a verdict: run them twice
                # more, alone, and call anything that passed once a flake.
                note(f"cargo: re-running {len(suspects)} failing test(s) twice")
                again = [rerun(inv, suspects), rerun(inv, suspects)]
                for tid in suspects:
                    seen = [results["status"][tid]] + [a.get(tid, "not_run") for a in again]
                    if "passed" in seen:
                        results["status"][tid] = "flaky"
                        results.setdefault("flaky", {})[tid] = dict(Counter(seen))
    return snapshot_of(inv, meta.get("describe", str(root)), results, meta)


def cmd_check(args) -> int:
    bdir = resolve_baseline(args.against)
    base = load_baseline(bdir)
    root = Path(args.root).resolve() if args.root else _use_rev(args.rev)
    cur = check_snapshot(root, args.static, args.results, rev=args.rev)
    ledger, errors = load_retired(Path(args.retired))
    F = compare(base, cur, ledger, errors, upstream_inventory())
    print(f"test-ledger --check{' --static' if args.static else ''}")
    print(f"tree      {cur.meta.get('describe')} (rift-wm {cur.meta.get('package_version', '?')}), "
          f"{cur.meta.get('source', 'copy')}"
          + (f", {len(cur.meta['dirty'])} uncommitted path(s)" if cur.meta.get("dirty") else ""))
    print(f"baseline  {base.label} (commit {str(base.meta.get('commit'))[:9]}): "
          + summarize(base)[0].split(None, 1)[1])
    for ln in summarize(cur, base):
        print(ln)
    if args.static or cur.status is None:
        print("results   not compared (static check: source inventory only)")
    print()
    print_findings(F, args.verbose)
    fails = [f for f in F if f.level == "FAIL"]
    reviews = [f for f in F if f.level == "REVIEW"]
    if any(f.code in ("missing", "lost-its-#[test]", "no-longer-compiled", "newly-ignored")
           for f in fails):
        print()
        print(RETIRE_HINT)
    if args.json:
        Path(args.json).write_text(json.dumps([f.as_dict() for f in F], indent=1, sort_keys=True) + "\n")
    verdict = "FAIL" if fails else "PASS"
    print(f"\nverdict   {verdict}: {len(fails)} failing finding(s), {len(reviews)} to review")
    return 1 if fails else 0


def simulate(side: str, base: Snapshot, rev: str, ledger: dict, errors: list, inspect=None):
    """Merge upstream into a scratch clone, resolving every conflict one way.

    The worst cases of the real resolution, priced before anyone starts it:
    `theirs` takes upstream's side of every conflict, `ours` the fork's. What
    the check reports against the result is the set of tests that live inside
    conflicting hunks or behind `mod` lines in them -- the ones the person
    resolving has to carry across by hand. The clone shares this repository's
    objects read-only; nothing here touches the checkout. `inspect`, if given,
    sees the clone before it is removed.
    """
    tmp = Path(tempfile.mkdtemp(prefix="test-ledger-merge-"))
    try:
        clone = tmp / "rift"
        note(f"cloning into {clone} and merging {UPSTREAM_TARGET}, every conflict to {side}")
        subprocess.run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(REPO), str(clone)],
                       check=True, env=GIT_ENV)
        git("fetch", "--quiet", "origin", f"refs/tags/{UPSTREAM_TARGET}:refs/tags/{UPSTREAM_TARGET}",
            repo=clone)
        git("-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", rev, repo=clone)
        git("-c", "user.name=test-ledger", "-c", "user.email=test-ledger@invalid", "merge",
            "--no-commit", "--no-ff", "-X", side, UPSTREAM_TARGET, check=False, repo=clone)
        # -X settles conflicting hunks only; a file one side deleted and the
        # other changed is settled here, the same way.
        for entry in git("status", "--porcelain=v1", "-z", repo=clone).split("\0"):
            code, path = entry[:2], entry[3:]
            if code not in ("UD", "DU", "AA", "UU", "AU", "UA", "DD"):
                continue
            ours_deleted, theirs_deleted = code[0] == "D", code[1] == "D"
            if (side == "theirs" and theirs_deleted) or (side == "ours" and ours_deleted):
                git("rm", "--quiet", "--", path, check=False, repo=clone)
            else:
                git("checkout", f"--{side}", "--", path, check=False, repo=clone)
                git("add", "--", path, check=False, repo=clone)
        cur = check_snapshot(clone, static=True, results_path=None)
        cur.meta["describe"] = f"{rev[:9]} + {UPSTREAM_TARGET}, conflicts -> {side}"
        F = compare(base, cur, ledger, errors, upstream_inventory())
        if inspect is not None:
            inspect(clone, cur, F)
        return cur, F
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_simulate(args) -> int:
    side = args.simulate_merge
    base = load_baseline(resolve_baseline(args.against))
    rev = git("rev-parse", f"{args.rev or 'HEAD'}^{{commit}}").strip()
    ledger, errors = load_retired(Path(args.retired))
    cur, F = simulate(side, base, rev, ledger, errors)
    print(f"test-ledger --simulate-merge {side}")
    print(f"tree      {cur.meta['describe']} (scratch clone, removed)")
    print(f"baseline  {base.label}: " + summarize(base)[0].split(None, 1)[1])
    for ln in summarize(cur, base):
        print(ln)
    print()
    print_findings(F, args.verbose)
    fails = [f for f in F if f.level == "FAIL"]
    by_code = Counter(f.code for f in fails)
    print(f"\nverdict   resolving every conflict to {side} would fail with {len(fails)} finding(s): "
          + ", ".join(f"{n} {c}" for c, n in by_code.most_common()))
    if args.json:
        Path(args.json).write_text(json.dumps([f.as_dict() for f in F], indent=1, sort_keys=True) + "\n")
    return 1 if fails else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true", help="record the current tree")
    mode.add_argument("--check", action="store_true", help="compare the current tree with a baseline")
    mode.add_argument("--selftest", action="store_true", help="prove --check fails when it should")
    mode.add_argument("--simulate-merge", choices=("theirs", "ours"), metavar="SIDE",
                      help=f"merge {UPSTREAM_TARGET} into a scratch clone, every conflict to SIDE "
                      "(theirs or ours), and check the result")
    ap.add_argument("--against", metavar="NAME", help="baseline directory name or path (default: newest)")
    ap.add_argument("--static", action="store_true", help="source inventory only; do not run cargo")
    ap.add_argument("--rev", metavar="REV", help="record or check a clean export of this commit "
                    "instead of the working tree")
    ap.add_argument("--runs", type=int, default=BASELINE_RUNS, help="--baseline: serial cargo runs")
    ap.add_argument("--label", help="--baseline: directory name (default: git describe --tags --always --dirty)")
    ap.add_argument("--force", action="store_true", help="--baseline: record over unexplained losses")
    ap.add_argument("--retired", default=str(RETIRED), help=argparse.SUPPRESS)
    ap.add_argument("--root", help=argparse.SUPPRESS)
    ap.add_argument("--results", help=argparse.SUPPRESS)
    ap.add_argument("--json", metavar="PATH", help="--check: also write the findings as JSON")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.baseline:
            return cmd_baseline(args)
        if args.check:
            return cmd_check(args)
        if args.simulate_merge:
            return cmd_simulate(args)
    finally:
        if CARGO_ROOT != REPO:
            shutil.rmtree(CARGO_ROOT, ignore_errors=True)
    import selftest
    return selftest.run(sys.modules[__name__], args)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.modules.setdefault("ledger", sys.modules[__name__])
    sys.path.insert(0, str(HERE))
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
