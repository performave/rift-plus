#!/usr/bin/env python3
"""build-release: the parts of building, signing, versioning and releasing this
fork that `cargo test` cannot see.

An upstream sync can break any of these without failing a single test: a
workflow that comes back pointed at upstream's infrastructure, a bundle
identifier that changes the designated requirement and costs every user their
Accessibility grant, a scripting addition signed with the hardened runtime so
Dock refuses it, a version string that has lost the fork suffix. This records
how the current tree behaves in each of those places, and says afterwards
exactly what moved.

  check.py --baseline              record baseline/<git describe --tags --always --dirty>/
  check.py --check                 compare this tree against the newest baseline
  check.py --selftest              mutate copies of files and baselines; every
                                   mutation has to be reported
  check.py --check --static        files and git only: no cargo, no keychain

Exit status: 0 nothing changed, 1 a regression, 2 something it guards could not
be measured, 3 only changes to review. README.md has the rest.

Python 3 standard library only, and nothing here runs the built rift beyond
`--version` and `help`.
"""
from __future__ import annotations

import argparse
import copy
import difflib
import glob
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, "..", ".."))
BASELINE_DIR = os.path.join(HERE, "baseline")

# Bumped whenever the recorded shape of a section changes, so that a check can
# tell a difference in the harness from a difference in the tree.
FORMAT = 1

SECTIONS = ["toolchain", "build", "osax", "binaries", "signing", "versioning", "workflows", "hygiene"]
# What --static still collects. osax and signing contribute only the parts that
# need no build and no keychain.
STATIC_SECTIONS = ["toolchain", "osax", "signing", "versioning", "workflows", "hygiene"]

# A README that grows into a manual stops being read (CONTRIBUTING.md). It is
# about 5 KiB today; past this it has started to absorb what belongs in docs/.
README_MAX_BYTES = 8192
# Release-fast binaries move by a few percent with any real change; a merge
# that pulls in a new crate or drops a framework moves them by more.
SIZE_TOLERANCE = 0.15
OSAX_SIZE_TOLERANCE = 0.25
CERT_WARN_DAYS = 30
HELP_CALL_LIMIT = 2000

FORK_VERSION_RE = re.compile(
    r"^(?P<base>(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*))-plus\.(?P<n>[1-9][0-9]*)$")
# build.rs: the bare version on a clean tagged tree, otherwise
# <version>+<12-hex HEAD>[.dirty].
VERSION_LINE_RE = re.compile(
    r"^(?P<bin>\S+) (?P<version>[0-9A-Za-z.-]+?)(?:\+(?P<hash>[0-9a-f]{12})(?P<dirty>\.dirty)?)?$")
JUSTFILE_IDENTITY_RE = re.compile(
    r'^identity\s*:=\s*env\(\s*"RIFT_CODESIGN_IDENTITY"\s*,\s*"([^"]*)"\s*\)', re.M)
UPSTREAM_OWNER = "acsandmann"
FORK_OWNER = "performave"
OSAX_UNIT_TEST = "sys::osax::tests::version_matches_the_payload_header"

# Everything build.rs watches. A file outside these can make `git diff HEAD`
# dirty without rerunning the build script, so the binary then claims a clean
# tree it was not built from.
BUILD_RS_WATCHES = ("src/", "Cargo.toml", "Cargo.lock", "build.rs", "assets/", "crates/")


# ---------------------------------------------------------------- utilities

# /usr/bin/python3 is an xcrun shim, and xcrun exports SDKROOT to what it runs.
# Inherited by cargo, that would link this run against another SDK than the
# same run under any other python3, and the LC_BUILD_VERSION stamp would move
# for no reason in the tree. An SDKROOT the shim injected is dropped here, and
# said so in the header.
INJECTED_SDKROOT = None
if os.environ.get("SDKROOT") and ("/Contents/Developer/usr/bin/" in sys.executable or
                                  sys.executable.startswith("/Library/Developer/CommandLineTools/")):
    INJECTED_SDKROOT = os.environ.pop("SDKROOT")

def run(cmd, cwd=None, env=None, timeout=120, input=None):
    """(returncode, stdout, stderr) as text; never raises for a missing tool."""
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, input=input, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError as error:
        return 127, "", str(error)
    except subprocess.TimeoutExpired as error:
        def text(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else (value or "")
        return 124, text(error.stdout), text(error.stderr) + f"\n(timed out after {timeout}s)"


def git_env():
    # The upstream remote is a blob:none partial clone. A `git show` of a blob
    # nobody fetched would otherwise go to the network in the middle of a run.
    env = dict(os.environ)
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(ctx, *args, timeout=60):
    return run(["git", "-C", ctx.git_root] + list(args), env=git_env(), timeout=timeout)


def read(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (OSError, UnicodeDecodeError):
        return default


def read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def sha256(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def dump_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def scrub(text, ctx=None):
    """Make a message deterministic and private: no checkout path, no home."""
    if text is None:
        return None
    pairs = [(REPO, "<repo>")]
    if ctx is not None:
        pairs += [(ctx.tmp, "<tmp>"), (ctx.root, "<repo>"), (ctx.git_root, "<repo>"),
                  (os.path.realpath(ctx.tmp), "<tmp>"), (os.path.realpath(ctx.root), "<repo>")]
    for old, new in sorted(set(pairs), key=lambda pair: len(pair[0] or ""), reverse=True):
        if old:
            text = text.replace(old, new)
    text = text.replace(os.path.expanduser("~"), "~")
    text = re.sub(r"/(private/)?var/folders/[^\s'\"]+", "<tmp>", text)
    # Cargo's per-build hashes in artefact names change with every profile.
    text = re.sub(r"\b((?:rift[-_]wm|rift[-_]cli|rift)-)[0-9a-f]{16}\b", r"\1<hash>", text)
    return text


def head_lines(text, n=12):
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return lines[:n]


def fmt_value(value):
    if isinstance(value, (dict, list)):
        text = json.dumps(value, sort_keys=True)
        return text if len(text) <= 160 else text[:157] + "..."
    return repr(value)


class Findings:
    """What a run found. Severities, worst first:

    regression  an invariant broke, or a guarded value moved the wrong way
    error       something guarded could not be measured (exit 2, not a pass)
    review      a change a person should look at; possibly deliberate
    standing    a known problem the baseline already carries, printed each run
    info        context: versions, toolchains, things that got better
    """

    ORDER = ["regression", "error", "review", "standing", "info"]
    LABEL = {"regression": "REGRESSION", "error": "NOT MEASURED", "review": "REVIEW",
             "standing": "standing", "info": "info"}

    def __init__(self):
        self.items = []

    def add(self, severity, fid, message, detail=None):
        assert severity in self.ORDER, severity
        self.items.append({"severity": severity, "id": fid, "message": message, "detail": detail})

    def of(self, severity):
        return [f for f in self.items if f["severity"] == severity]

    def ids(self, severity=None):
        return [f["id"] for f in self.items if severity is None or f["severity"] == severity]

    def exit_code(self):
        if self.of("regression"):
            return 1
        if self.of("error"):
            return 2
        if self.of("review"):
            return 3
        return 0

    def print(self, out=None, detail_lines=40):
        out = out or sys.stdout
        for severity in self.ORDER:
            for f in self.of(severity):
                print(f"  {self.LABEL[severity]:<12} [{f['id']}] {f['message']}", file=out)
                if f["detail"]:
                    detail = f["detail"] if isinstance(f["detail"], str) else json.dumps(
                        f["detail"], indent=2, sort_keys=True)
                    lines = detail.rstrip("\n").splitlines()
                    for line in lines[:detail_lines]:
                        print(f"  {'':<12}   {line}", file=out)
                    if len(lines) > detail_lines:
                        print(f"  {'':<12}   ... {len(lines) - detail_lines} more lines", file=out)

    def summary(self):
        counts = {s: len(self.of(s)) for s in self.ORDER}
        return (f"{counts['regression']} regression(s), {counts['error']} not measured, "
                f"{counts['review']} to review, {counts['standing']} standing")


class Ctx:
    """Where the files are, where git is, and what this run may do.

    `root` and `git_root` differ only in the selftest, which mutates a copy of
    the tree while asking the real repository about tags and history.
    """

    def __init__(self, root=REPO, git_root=None, static=False, toolchain=None,
                 also_toolchains=(), quiet=False):
        self.root = root
        self.git_root = git_root or root
        self.static = static
        self.toolchain = toolchain
        self.also_toolchains = list(also_toolchains)
        self.quiet = quiet
        self.tmp = tempfile.mkdtemp(prefix="rift-build-release-")
        self.executables = {}      # name -> path, from the release-fast build
        self.out_dir = None        # build.rs OUT_DIR of that build
        self.target_dir = None     # CARGO_TARGET_DIR override, if any
        self.worktree = False      # measuring a detached worktree of HEAD
        self.cache = {}

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def say(self, message):
        if not self.quiet:
            print(message, flush=True)

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------- YAML, the subset workflows use
#
# The standard library has no YAML parser, and the harness must not need one
# installed. GitHub workflows use a small, regular subset: block mappings and
# sequences, `|`/`>` block scalars, quoted and plain scalars, and one-line flow
# sequences. Scalars stay strings (`on` is the key "on", not True), which is
# what every reader below wants anyway.

class YamlError(Exception):
    pass


_KEY_RE = re.compile(r"""^(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"\[\]{},-][^#]*?|-[^\s#][^#]*?)\s*:(?:\s+|$)""")


def _strip_comment(text):
    quote = None
    for i, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"" and (i == 0 or text[i - 1] in " \t[{,:"):
            quote = ch
        elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i].rstrip()
    return text.rstrip()


def _split_flow(text):
    items, depth, quote, current = [], 0, None, ""
    for ch in text:
        if quote:
            current += ch
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            items.append(current.strip())
            current = ""
            continue
        current += ch
    if current.strip():
        items.append(current.strip())
    return items


def _scalar(text):
    text = text.strip()
    if text == "" or text == "~" or text == "null":
        return None
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        try:
            return json.loads(text)
        except ValueError:
            return text[1:-1]
    if text.startswith("'") and text.endswith("'") and len(text) >= 2:
        return text[1:-1].replace("''", "'")
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(item) for item in _split_flow(text[1:-1])]
    if text.startswith("{") and text.endswith("}"):
        out = {}
        for item in _split_flow(text[1:-1]):
            key, _, value = item.partition(":")
            out[_scalar(key)] = _scalar(value)
        return out
    return text


class _Yaml:
    def __init__(self, text):
        self.lines = text.replace("\t", "    ").split("\n")
        self.duplicates = []

    def significant(self, i):
        while i < len(self.lines):
            stripped = self.lines[i].strip()
            if stripped and not stripped.startswith("#"):
                return i
            i += 1
        return i

    def indent(self, i):
        line = self.lines[i]
        return len(line) - len(line.lstrip(" "))

    def parse(self):
        i = self.significant(0)
        if i < len(self.lines) and self.lines[i].strip() == "---":
            i = self.significant(i + 1)
        if i >= len(self.lines):
            return None
        value, i = self.block(i, self.indent(i))
        i = self.significant(i)
        if i < len(self.lines):
            raise YamlError(f"line {i + 1}: unexpected content {self.lines[i].strip()!r}")
        return value

    def block(self, i, indent):
        content = self.lines[i].lstrip(" ")
        if content == "-" or content.startswith("- "):
            return self.sequence(i, indent)
        return self.mapping(i, indent)

    def mapping(self, i, indent):
        out = {}
        while True:
            i = self.significant(i)
            if i >= len(self.lines) or self.indent(i) < indent:
                return out, i
            if self.indent(i) > indent:
                raise YamlError(f"line {i + 1}: unexpected indentation")
            content = self.lines[i].lstrip(" ")
            if content == "-" or content.startswith("- "):
                return out, i
            m = _KEY_RE.match(content)
            if not m:
                raise YamlError(f"line {i + 1}: expected 'key: value', got {content!r}")
            key = _scalar(m.group("key"))
            if key in out:
                self.duplicates.append(f"line {i + 1}: {key}")
            i, out[key] = self.value(i, indent, content[m.end():])

    def value(self, i, indent, rest):
        rest = _strip_comment(rest)
        if re.match(r"^[|>][+-]?[0-9]?$", rest):
            return self.block_scalar(i, indent, rest)
        if rest == "":
            j = self.significant(i + 1)
            if j < len(self.lines):
                content = self.lines[j].lstrip(" ")
                if self.indent(j) > indent or (
                        self.indent(j) == indent and (content == "-" or content.startswith("- "))):
                    return self.block(j, self.indent(j))[::-1]
            return i + 1, None
        # A plain scalar may continue on more deeply indented lines.
        j = i + 1
        parts = [rest]
        while not rest.startswith(("'", '"', "[", "{")):
            k = self.significant(j)
            if k >= len(self.lines) or self.indent(k) <= indent:
                break
            parts.append(_strip_comment(self.lines[k].strip()))
            j = k + 1
        return j, _scalar(" ".join(parts))

    def sequence(self, i, indent):
        out = []
        while True:
            i = self.significant(i)
            if i >= len(self.lines) or self.indent(i) < indent:
                return out, i
            content = self.lines[i].lstrip(" ")
            if self.indent(i) > indent or not (content == "-" or content.startswith("- ")):
                if self.indent(i) == indent:
                    return out, i
                raise YamlError(f"line {i + 1}: unexpected indentation in a sequence")
            body = content[1:].lstrip(" ")
            column = indent + (len(content) - len(body))
            if _strip_comment(body) == "":
                j = self.significant(i + 1)
                if j < len(self.lines) and self.indent(j) > indent:
                    value, i = self.block(j, self.indent(j))
                else:
                    value, i = None, i + 1
            elif _KEY_RE.match(body) or body.startswith("- "):
                # The first key of a mapping item shares the dash's line; seen
                # from the mapping, it simply starts at the item's column.
                self.lines[i] = " " * column + body
                value, i = self.block(i, column)
            else:
                i, value = self.value(i, indent, body)
            out.append(value)

    def block_scalar(self, i, indent, header):
        style, chomp = header[0], ("+" if "+" in header else "-" if "-" in header else "")
        explicit = re.search(r"[0-9]", header)
        j, body, block_indent = i + 1, [], None
        while j < len(self.lines):
            line = self.lines[j]
            if line.strip() == "":
                body.append("")
                j += 1
                continue
            ind = len(line) - len(line.lstrip(" "))
            if block_indent is None:
                if ind <= indent:
                    break
                block_indent = indent + int(explicit.group()) if explicit else ind
            if ind < block_indent:
                break
            body.append(line[block_indent:])
            j += 1
        while body and body[-1] == "" and chomp != "+":
            body.pop()
        if style == ">":
            folded, paragraph = [], []
            for line in body:
                if line == "" or line.startswith(" "):
                    if paragraph:
                        folded.append(" ".join(paragraph))
                        paragraph = []
                    folded.append(line)
                else:
                    paragraph.append(line)
            if paragraph:
                folded.append(" ".join(paragraph))
            body = folded
        text = "\n".join(body)
        if chomp != "-" and body:
            text += "\n"
        return j, text


def yaml_load(text):
    return _Yaml(text).parse()


def yaml_load_checked(text):
    """The document, and every key that appears twice in one mapping. GitHub
    refuses such a workflow outright, as 'a workflow file issue', where most
    YAML libraries keep the last one quietly -- the two `ref:` keys the
    v0.5.10 sync left in release.yml did exactly that."""
    parser = _Yaml(text)
    return parser.parse(), parser.duplicates


# ---------------------------------------------------------------- GitHub expressions
#
# Enough of the `${{ }}` language to evaluate a workflow's `if:` conditions and
# `env:` values the way Actions would: contexts, property access, ! && || with
# value semantics and short-circuiting, comparisons (case-insensitive for
# strings), literals and the status functions. Short-circuiting is the point:
# it is what makes `mode != 'adhoc' && secrets.X || ''` not read the secret in
# adhoc mode, and the secrets context records every read.

class ExprError(Exception):
    pass


_TOKEN_RE = re.compile(r"""\s*(?:(?P<op>\|\||&&|==|!=|<=|>=|[!<>()\[\],.*])|(?P<str>'(?:[^']|'')*')|(?P<num>-?[0-9]+(?:\.[0-9]+)?)|(?P<id>[A-Za-z_][A-Za-z0-9_-]*))""")


class TrackingDict(dict):
    """A context whose missing keys read as `default`, recording every read."""

    def __init__(self, values=None, default=None):
        super().__init__(values or {})
        self.default = default
        self.reads = set()

    def lookup(self, key):
        self.reads.add(key)
        return self.get(key, self.default)


def _tokens(text):
    pos, out = 0, []
    text = text.strip()
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m or m.end() == pos:
            raise ExprError(f"cannot read {text[pos:]!r} in {text!r}")
        pos = m.end()
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
    return out


class _ExprParser:
    def __init__(self, text):
        self.tokens = _tokens(text)
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else (None, None)

    def take(self, value=None):
        tok = self.peek()
        if value is not None and tok[1] != value:
            raise ExprError(f"expected {value!r}, got {tok[1]!r}")
        self.pos += 1
        return tok

    def parse(self):
        node = self.or_()
        if self.pos != len(self.tokens):
            raise ExprError(f"trailing {self.peek()[1]!r}")
        return node

    def or_(self):
        node = self.and_()
        while self.peek()[1] == "||":
            self.take()
            node = ("or", node, self.and_())
        return node

    def and_(self):
        node = self.cmp()
        while self.peek()[1] == "&&":
            self.take()
            node = ("and", node, self.cmp())
        return node

    def cmp(self):
        node = self.unary()
        if self.peek()[1] in ("==", "!=", "<", ">", "<=", ">="):
            op = self.take()[1]
            node = ("cmp", op, node, self.unary())
        return node

    def unary(self):
        if self.peek()[1] == "!":
            self.take()
            return ("not", self.unary())
        return self.postfix(self.primary())

    def primary(self):
        kind, value = self.take()
        if value == "(":
            node = self.or_()
            self.take(")")
            return node
        if kind == "str":
            return ("lit", value[1:-1].replace("''", "'"))
        if kind == "num":
            return ("lit", float(value) if "." in value else int(value))
        if kind == "id":
            if value in ("true", "false"):
                return ("lit", value == "true")
            if value == "null":
                return ("lit", None)
            if self.peek()[1] == "(":
                self.take()
                args = []
                while self.peek()[1] != ")":
                    args.append(self.or_())
                    if self.peek()[1] == ",":
                        self.take()
                self.take(")")
                return ("call", value.lower(), args)
            return ("ctx", value)
        raise ExprError(f"unexpected {value!r}")

    def postfix(self, node):
        while True:
            if self.peek()[1] == ".":
                self.take()
                kind, name = self.take()
                node = ("prop", node, ("lit", name))
            elif self.peek()[1] == "[":
                self.take()
                key = self.or_()
                self.take("]")
                node = ("prop", node, key)
            else:
                return node


def gh_truthy(value):
    if value is None or value is False or value == "" or value == 0:
        return False
    if isinstance(value, float) and value != value:
        return False
    return True


def _gh_number(value):
    if value is None:
        return 0
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if value.strip() == "":
            return 0
        try:
            return float(value)
        except ValueError:
            return float("nan")
    return float("nan")


def gh_str(value):
    if value is None:
        return ""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def gh_eval(node, contexts, status_ok=True):
    kind = node[0]
    if kind == "lit":
        return node[1]
    if kind == "ctx":
        return contexts.get(node[1])
    if kind == "prop":
        obj = gh_eval(node[1], contexts, status_ok)
        key = gh_eval(node[2], contexts, status_ok)
        if isinstance(obj, TrackingDict):
            return obj.lookup(key)
        if isinstance(obj, dict):
            return obj.get(key)
        return None
    if kind == "not":
        return not gh_truthy(gh_eval(node[1], contexts, status_ok))
    if kind == "and":
        left = gh_eval(node[1], contexts, status_ok)
        return gh_eval(node[2], contexts, status_ok) if gh_truthy(left) else left
    if kind == "or":
        left = gh_eval(node[1], contexts, status_ok)
        return left if gh_truthy(left) else gh_eval(node[2], contexts, status_ok)
    if kind == "cmp":
        op = node[1]
        a = gh_eval(node[2], contexts, status_ok)
        b = gh_eval(node[3], contexts, status_ok)
        if isinstance(a, str) and isinstance(b, str):
            a, b = a.lower(), b.lower()
        elif type(a) is not type(b):
            a, b = _gh_number(a), _gh_number(b)
        if op == "==":
            return a == b
        if op == "!=":
            return a != b
        try:
            return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        except TypeError:
            return False
    if kind == "call":
        name, args = node[1], [gh_eval(a, contexts, status_ok) for a in node[2]]
        if name == "success":
            return status_ok
        if name == "failure":
            return not status_ok
        if name == "always":
            return True
        if name == "cancelled":
            return False
        if name in ("contains", "startswith", "endswith"):
            hay, needle = args[0], args[1]
            if name == "contains" and isinstance(hay, list):
                return any(gh_str(x).lower() == gh_str(needle).lower() for x in hay)
            hay, needle = gh_str(hay).lower(), gh_str(needle).lower()
            return {"contains": needle in hay, "startswith": hay.startswith(needle),
                    "endswith": hay.endswith(needle)}[name]
        if name == "format":
            text = gh_str(args[0])
            for n, arg in enumerate(args[1:]):
                text = text.replace("{" + str(n) + "}", gh_str(arg))
            return text
        if name == "tojson":
            return json.dumps(args[0])
        if name == "fromjson":
            try:
                return json.loads(gh_str(args[0]))
            except ValueError:
                return None
        if name == "hashfiles":
            return ""
        raise ExprError(f"unknown function {name}()")
    raise ExprError(f"unknown node {kind}")


def gh_expr(text, contexts, status_ok=True):
    return gh_eval(_ExprParser(text).parse(), contexts, status_ok)


def gh_interpolate(text, contexts):
    if text is None:
        return None
    if not isinstance(text, str):
        return text
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: gh_str(gh_expr(m.group(1), contexts)), text)


def gh_condition(cond, contexts, status_ok):
    """Whether a step with this `if:` runs. No `if:` means success()."""
    if cond is None:
        return status_ok
    text = str(cond).strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    explicit = re.search(r"\b(success|failure|always|cancelled)\s*\(", text)
    value = gh_truthy(gh_expr(text, contexts, status_ok))
    return value if explicit else (status_ok and value)


# ---------------------------------------------------------------- Mach-O
#
# Read directly rather than scraped from otool/vtool, whose output formats are
# Xcode's to change. Only what the checks use: slices, LC_BUILD_VERSION, the
# dylibs, and the section a bare binary's Info.plist is embedded in.

_CPU = {(0x0100000C, 0): "arm64", (0x0100000C, 1): "arm64v8", (0x0100000C, 2): "arm64e",
        (0x01000007, 3): "x86_64", (0x01000007, 8): "x86_64h", (7, 3): "i386"}
_PLATFORM = {1: "macos", 2: "ios", 6: "maccatalyst"}
_TOOL = {1: "clang", 2: "swift", 3: "ld", 4: "lld"}
_DYLIB_CMDS = {0xC: "load", 0x80000018: "weak", 0x8000001F: "reexport", 0x20: "lazy",
               0x80000023: "upward"}
LC_ID_DYLIB, LC_SEGMENT_64, LC_BUILD_VERSION = 0xD, 0x19, 0x32


def _version(v):
    major, minor, patch = v >> 16, (v >> 8) & 0xFF, v & 0xFF
    return f"{major}.{minor}" + (f".{patch}" if patch else "")


def macho_slices(data):
    """[(arch name, offset, size)] for a thin or fat Mach-O."""
    magic = struct.unpack(">I", data[:4])[0]
    if magic in (0xCAFEBABE, 0xCAFEBABF):
        count = struct.unpack(">I", data[4:8])[0]
        out = []
        for n in range(count):
            if magic == 0xCAFEBABE:
                cpu, sub, off, size, _ = struct.unpack(">IIIII", data[8 + n * 20:28 + n * 20])
            else:
                cpu, sub, off, size, _, _ = struct.unpack(">IIQQII", data[8 + n * 32:40 + n * 32])
            out.append((_CPU.get((cpu, sub & 0x00FFFFFF), f"cpu{cpu:#x}.{sub & 0xFFFFFF}"), off, size))
        return out
    if struct.unpack("<I", data[:4])[0] == 0xFEEDFACF:
        cpu, sub = struct.unpack("<II", data[4:12])
        return [(_CPU.get((cpu, sub & 0x00FFFFFF), f"cpu{cpu:#x}.{sub & 0xFFFFFF}"), 0, len(data))]
    raise ValueError("not a 64-bit Mach-O")


def macho_slice_info(data, base):
    magic, _, _, filetype, ncmds, _, _, _ = struct.unpack("<IIIIIIII", data[base:base + 32])
    if magic != 0xFEEDFACF:
        raise ValueError("not a 64-bit Mach-O slice")
    info = {"filetype": {2: "execute", 6: "dylib", 8: "bundle"}.get(filetype, str(filetype)),
            "dylibs": [], "build": None, "id": None}
    sections = {}
    p = base + 32
    for _ in range(ncmds):
        cmd, size = struct.unpack("<II", data[p:p + 8])
        if cmd in _DYLIB_CMDS or cmd == LC_ID_DYLIB:
            name_off = struct.unpack("<I", data[p + 8:p + 12])[0]
            name = data[p + name_off:p + size].split(b"\0", 1)[0].decode(errors="replace")
            if cmd == LC_ID_DYLIB:
                info["id"] = name
            else:
                info["dylibs"].append(name if cmd == 0xC else f"{name} ({_DYLIB_CMDS[cmd]})")
        elif cmd == LC_BUILD_VERSION:
            platform, minos, sdk, ntools = struct.unpack("<IIII", data[p + 8:p + 24])
            tools = []
            for t in range(ntools):
                tool, ver = struct.unpack("<II", data[p + 24 + t * 8:p + 32 + t * 8])
                tools.append(f"{_TOOL.get(tool, tool)} {_version(ver)}")
            info["build"] = {"platform": _PLATFORM.get(platform, str(platform)),
                             "minos": _version(minos), "sdk": _version(sdk), "tools": tools}
        elif cmd == LC_SEGMENT_64:
            nsects = struct.unpack("<I", data[p + 64:p + 68])[0]
            q = p + 72
            for _ in range(nsects):
                sect = data[q:q + 16].split(b"\0", 1)[0].decode()
                seg = data[q + 16:q + 32].split(b"\0", 1)[0].decode()
                _, sect_size, sect_off = struct.unpack("<QQI", data[q + 32:q + 52])
                sections[f"{seg},{sect}"] = (base + sect_off, sect_size)
                q += 80
        p += size
    info["sections"] = sections
    return info


def macho_facts(path):
    """Per-architecture facts about one Mach-O file, plus its embedded plist."""
    data = read_bytes(path)
    if data is None:
        return None
    out = {"size_kib": round(len(data) / 1024), "slices": {}}
    plist = None
    for arch, off, size in macho_slices(data):
        info = macho_slice_info(data, off)
        out["slices"][arch] = {"filetype": info["filetype"], "build": info["build"],
                               "dylibs": sorted(info["dylibs"])}
        section = info["sections"].get("__TEXT,__info_plist")
        if section and plist is None:
            try:
                plist = plistlib.loads(data[section[0]:section[0] + section[1]])
            except Exception as error:  # a malformed plist is itself the finding
                plist = {"_unreadable": str(error)}
    out["info_plist"] = plist
    return out


def lipo_archs(path):
    rc, out, err = run(["lipo", "-archs", path])
    return sorted(out.split()) if rc == 0 else None


def codesign_facts(path, arch=None):
    """What `codesign -dv` says about one file (or one slice of it)."""
    cmd = ["codesign", "-dv", "--verbose=4"] + (["--arch", arch] if arch else []) + [path]
    rc, out, err = run(cmd, timeout=60)
    text = out + err
    if "not signed at all" in text:
        return {"signed": False}
    if rc != 0:
        return {"signed": None, "error": scrub(head_lines(text, 3)[-1] if text.strip() else f"rc {rc}")}
    facts = {"signed": True, "authority": [], "flags": [], "team": None, "identifier": None,
             "signature": None, "runtime_version": None}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "Authority":
            facts["authority"].append(value)
        elif key == "Identifier":
            facts["identifier"] = value
        elif key == "TeamIdentifier":
            facts["team"] = None if value == "not set" else value
        elif key == "Signature":
            facts["signature"] = value
        elif key == "Runtime Version":
            facts["runtime_version"] = value
        elif key.startswith("CodeDirectory"):
            m = re.search(r"flags=0x[0-9a-f]+\(([^)]*)\)", line)
            if m and m.group(1) != "none":
                facts["flags"] = sorted(m.group(1).split(","))
    if facts["signature"] is None and not facts["authority"]:
        facts["signature"] = "unknown"
    return facts


def designated_requirement(path):
    rc, out, err = run(["codesign", "-dr", "-", path], timeout=60)
    text = (out + err).strip()
    m = re.search(r"designated => (.*)", text)
    return m.group(1).strip() if m else None


def codesign_sign(path, identity, extra=(), timeout=120):
    """Sign one file. The timeout is for the keychain prompt nobody answers."""
    return run(["codesign", "--force"] + list(extra) + ["--sign", identity, path], timeout=timeout)


# ---------------------------------------------------------------- toolchain

def rustc_facts(toolchain=None, cwd=REPO):
    rc, out, err = run(["rustc"] + ([f"+{toolchain}"] if toolchain else []) + ["-vV"], cwd=cwd)
    if rc != 0:
        return {"error": scrub((head_lines(err, 3) or [f"exit {rc}"])[-1])}
    fields = {}
    for line in out.splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            fields[key.strip()] = value.strip()
    return {"release": fields.get("release"), "commit": (fields.get("commit-hash") or "")[:9],
            "host": fields.get("host"), "llvm": fields.get("LLVM version")}


def sdk_version(sdk_path):
    text = read(os.path.join(sdk_path, "SDKSettings.json")) if sdk_path else None
    try:
        return json.loads(text).get("Version") if text else None
    except ValueError:
        return None


def collect_toolchain(ctx):
    """Which toolchain built this, and which one the tree asks for.

    Environment, not tree: nothing here is a regression by itself. It is
    recorded so a check can say which toolchain each side was built with --
    the v0.8.6 merge needs Rust 1.100 (the cgs crate uses
    `AtomicUsize::try_update`), and a binary's SDK stamp follows Xcode.
    """
    tc = ctx.toolchain
    plus = [f"+{tc}"] if tc else []
    facts = {"rustc": rustc_facts(tc, ctx.root)}
    rc, out, _ = run(["cargo"] + plus + ["-V"], cwd=ctx.root)
    facts["cargo"] = out.strip() if rc == 0 else None
    rc, out, _ = run(["rustup", "show", "active-toolchain"], cwd=ctx.root)
    active = out.strip().split(" ")[0] if rc == 0 and out.strip() else None
    facts["toolchain"] = tc or active
    facts["_rustup_default"] = active
    rc, out, _ = run(["rustup", "toolchain", "list"])
    facts["_installed_toolchains"] = sorted(l.split()[0] for l in out.splitlines() if l.strip()) if rc == 0 else []
    rc, out, _ = run(["rustup", "target", "list", "--installed"] + (["--toolchain", tc] if tc else []),
                     cwd=ctx.root)
    facts["targets"] = sorted(out.split()) if rc == 0 else []
    # What the tree itself pins. These decide the toolchain before anything on
    # the machine does, and upstream v0.8.6 brings a .cargo/config.toml.
    pins = {}
    for name in ("rust-toolchain", "rust-toolchain.toml", ".cargo/config.toml", ".cargo/config"):
        text = read(ctx.path(name))
        if text is not None:
            pins[name] = text.strip()
    facts["pins"] = pins
    facts["rust_version"] = cargo_package_field(read(ctx.path("Cargo.toml")) or "", "rust-version")

    rc, out, _ = run(["xcode-select", "-p"])
    facts["developer_dir"] = out.strip() if rc == 0 else None
    rc, out, _ = run(["xcodebuild", "-version"], timeout=60)
    m = re.search(r"Xcode (\S+)\s+Build version (\S+)", out)
    facts["xcode"] = f"{m.group(1)} ({m.group(2)})" if m else None
    rc, out, _ = run(["xcrun", "clang", "--version"], timeout=60)
    facts["clang"] = out.splitlines()[0].strip() if rc == 0 and out else None
    rc, out, err = run(["xcrun", "ld", "-v"], timeout=60)
    m = re.search(r"PROJECT:(\S+)", out + err)
    facts["ld"] = m.group(1) if m else None
    # Two SDKs can be in play at once: rustc's linker driver takes Xcode's,
    # while `xcrun clang` in build.rs can resolve the Command Line Tools'. The
    # binaries' LC_BUILD_VERSION says which each one actually got.
    rc, out, _ = run(["xcrun", "--show-sdk-path"], timeout=60)
    xcrun_sdk = out.strip() if rc == 0 else None
    facts["sdk_xcrun"] = {"path": scrub(xcrun_sdk), "version": sdk_version(xcrun_sdk)}
    xcode_sdk = (os.path.join(facts["developer_dir"], "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk")
                 if facts["developer_dir"] else None)
    facts["sdk_developer_dir"] = {"path": scrub(xcode_sdk) if xcode_sdk and os.path.exists(xcode_sdk) else None,
                                  "version": sdk_version(xcode_sdk)}
    env = {}
    for key in ("SDKROOT", "DEVELOPER_DIR", "MACOSX_DEPLOYMENT_TARGET", "RUSTFLAGS", "CARGO_TARGET_DIR",
                "RUSTUP_TOOLCHAIN", "CARGO_BUILD_TARGET"):
        if os.environ.get(key):
            env[key] = scrub(os.environ[key])
    facts["env"] = env
    rc, out, _ = run(["sw_vers"])
    host = dict(re.findall(r"^(\w+):\s*(.*)$", out, re.M)) if rc == 0 else {}
    facts["_host"] = f"macOS {host.get('ProductVersion')} ({host.get('BuildVersion')})" if host else None
    rc, out, _ = run(["uname", "-m"])
    facts["host_arch"] = out.strip()
    return facts


def toolchain_line(t):
    if not t:
        return "(not recorded)"
    r = t.get("rustc") or {}
    return (f"rustc {r.get('release')} [{t.get('toolchain')}], Xcode {t.get('xcode')}, "
            f"{t.get('ld')}, SDK {(t.get('sdk_developer_dir') or {}).get('version')} (Xcode) / "
            f"{(t.get('sdk_xcrun') or {}).get('version')} (xcrun)")


# ---------------------------------------------------------------- build

def cargo_run(ctx, args, toolchain=None, target_dir=None, timeout=3600):
    """cargo with JSON messages. Lock waits are echoed as they happen: the
    target directory is shared, and a silent wait reads as a hang."""
    cmd = ["cargo"] + ([f"+{toolchain}"] if toolchain else []) + args + ["--message-format=json"]
    env = dict(os.environ)
    if target_dir:
        env["CARGO_TARGET_DIR"] = target_dir
    start = time.time()
    p = subprocess.Popen(cmd, cwd=ctx.root, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    out_chunks, err_lines = [], []

    def pump_err():
        for line in p.stderr:
            err_lines.append(line)
            if "Blocking waiting" in line:
                ctx.say("      " + line.strip())

    def pump_out():
        out_chunks.append(p.stdout.read())

    threads = [threading.Thread(target=pump_err, daemon=True),
               threading.Thread(target=pump_out, daemon=True)]
    for t in threads:
        t.start()
    try:
        rc = p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = 124
    for t in threads:
        t.join(10)
    messages = []
    for line in "".join(out_chunks).splitlines():
        if line.startswith("{"):
            try:
                messages.append(json.loads(line))
            except ValueError:
                pass
    return {"rc": rc, "messages": messages, "stderr": "".join(err_lines),
            "seconds": time.time() - start}


def _ours(ctx, package_id):
    # Cargo reports the canonical path: /private/var/..., where $TMPDIR says /var/...
    return any(f"path+file://{root}" in (package_id or "")
               for root in {ctx.root, os.path.realpath(ctx.root)})


def summarize_cargo(ctx, result):
    warnings, errors = [], []
    for m in result["messages"]:
        if m.get("reason") != "compiler-message" or not _ours(ctx, m.get("package_id")):
            continue
        msg = m.get("message") or {}
        level, text = msg.get("level", ""), msg.get("message", "")
        if level not in ("warning", "error") or re.match(
                r"^(\d+ warnings? emitted|aborting due to|\d+ warnings? generated)", text):
            continue
        code = (msg.get("code") or {}).get("code") or "-"
        span = next((s for s in msg.get("spans") or [] if s.get("is_primary")), None)
        where = span["file_name"] if span else ""
        if level == "warning":
            warnings.append(f"{code} {where}: {text}")
        else:
            errors.extend(head_lines(msg.get("rendered") or f"error[{code}] {where}: {text}", 8))
    unique = sorted(set(scrub(w, ctx) for w in warnings))
    kinds = {}
    for w in unique:
        kinds[w.split(" ", 1)[0]] = kinds.get(w.split(" ", 1)[0], 0) + 1
    # Warnings cargo prints itself: build-script `cargo:warning=`s, manifest keys.
    cargo_warnings = sorted(set(
        scrub(l.strip(), ctx) for l in result["stderr"].splitlines()
        if l.startswith("warning:") and not re.search(r"generated \d+ warnings?|warnings? emitted", l)))
    facts = {"ok": result["rc"] == 0, "warnings": len(warnings), "warnings_unique": len(unique),
             "warning_kinds": kinds, "warning_list": unique[:200], "cargo_warnings": cargo_warnings[:50]}
    foreign = foreign_build_script(ctx, result["stderr"])
    if foreign:
        facts["foreign_build_script"] = foreign
    if result["rc"] != 0:
        stderr_errors = [l for l in result["stderr"].splitlines() if l.startswith("error")]
        facts["errors"] = [scrub(l, ctx) for l in (errors or stderr_errors or
                                                   head_lines(result["stderr"], 8))][:24]
    return facts


def foreign_build_script(ctx, text):
    """build.rs finds src/osax through env!("CARGO_MANIFEST_DIR"), which is
    fixed when the build script is compiled. Cargo hashes a workspace by its
    relative paths, so a copy of the tree built into the same target directory
    leaves a build-script binary that this checkout reuses -- pointed at the
    copy's src/osax, which may no longer exist."""
    m = re.search(r"rerun-if-changed=(\S+?)/src/osax/payload\.m", text or "")
    if m and os.path.realpath(m.group(1)) != os.path.realpath(ctx.root):
        return scrub(m.group(1), ctx)
    return None


def alt_target_dir(toolchain):
    # Never the shared target/: a second toolchain there would overwrite the
    # target/release-fast binaries other people are using with its own.
    return os.path.join(REPO, "target", "harness-build-release", re.sub(r"[^A-Za-z0-9._-]", "_", toolchain))


def collect_build(ctx, toolchain_facts):
    facts = {"toolchain": toolchain_facts.get("toolchain"),
             "rustc": (toolchain_facts.get("rustc") or {}).get("release")}
    tc, target_dir = ctx.toolchain, ctx.target_dir

    def step(label, args, key):
        ctx.say(f"  cargo {' '.join(args)}")
        result = cargo_run(ctx, args, toolchain=tc, target_dir=target_dir)
        facts[key] = summarize_cargo(ctx, result)
        ctx.say(f"    {'ok' if facts[key]['ok'] else 'FAILED'} in {result['seconds']:.0f}s, "
                f"{facts[key]['warnings_unique']} warning(s)")
        return result

    step("check", ["check", "--locked", "--all-targets"], "check")
    result = step("release-fast", ["build", "--locked", "--profile", "release-fast", "--bins"], "release_fast")
    for m in result["messages"]:
        if not _ours(ctx, m.get("package_id")):
            continue
        if m.get("reason") == "compiler-artifact" and m.get("executable"):
            ctx.executables[m["target"]["name"]] = m["executable"]
        if (m.get("reason") == "build-script-executed" and m.get("out_dir")
                and re.search(r"[#/ ]rift-wm[@ ]|#rift-wm@", m["package_id"] + " ")):
            ctx.out_dir = m["out_dir"]
    if ctx.out_dir is None:
        # Older cargo spells package ids `rift-wm 0.5.10 (path+file://...)`.
        for m in result["messages"]:
            if m.get("reason") == "build-script-executed" and _ours(ctx, m.get("package_id")) \
                    and "rift-client" not in m["package_id"] and "rift-protocol" not in m["package_id"]:
                ctx.out_dir = m.get("out_dir")
    facts["release_fast"]["executables"] = sorted(ctx.executables)
    facts["release_fast"]["out_dir_found"] = bool(ctx.out_dir)

    # release.yml builds x86_64 too, and a merge can break it without the host
    # build noticing. Checked, not built: the link is the same driver.
    if "x86_64-apple-darwin" in toolchain_facts.get("targets", []):
        step("x86_64", ["check", "--locked", "--bins", "--target", "x86_64-apple-darwin"], "x86_64")
    else:
        facts["x86_64"] = {"skipped": f"x86_64-apple-darwin is not installed for {facts['toolchain']}"}
        ctx.say(f"  x86_64 check skipped: {facts['x86_64']['skipped']}")

    ctx.say(f"  cargo test --locked --lib -- --exact {OSAX_UNIT_TEST}")
    env = dict(os.environ)
    if target_dir:
        env["CARGO_TARGET_DIR"] = target_dir
    rc, out, err = run(["cargo"] + ([f"+{tc}"] if tc else []) +
                       ["test", "--locked", "--lib", "--", "--exact", OSAX_UNIT_TEST],
                       cwd=ctx.root, env=env, timeout=3600)
    m = re.search(r"test result: \w+\. (\d+) passed; (\d+) failed", out)
    ran = int(m.group(1)) + int(m.group(2)) if m else 0
    facts["osax_unit_test"] = {"name": OSAX_UNIT_TEST, "ran": ran,
                               "ok": rc == 0 and ran == 1 and int(m.group(2)) == 0 if m else False}
    if foreign_build_script(ctx, err + out):
        facts["osax_unit_test"]["foreign_build_script"] = foreign_build_script(ctx, err + out)
    if not facts["osax_unit_test"]["ok"]:
        facts["osax_unit_test"]["output"] = [scrub(l, ctx) for l in head_lines(err + out, 12)]
    ctx.say(f"    {'ok' if facts['osax_unit_test']['ok'] else 'FAILED'} ({ran} test ran)")

    facts["also"] = {}
    for other in ctx.also_toolchains:
        info = rustc_facts(other, ctx.root)
        if not info.get("release"):
            facts["also"][other] = {"installed": False}
            ctx.say(f"  {other}: not installed")
            continue
        # One target directory per checkout path as well as per toolchain:
        # build.rs's baked-in manifest dir makes a shared one poison itself.
        target = alt_target_dir(("worktree-" if ctx.worktree else "") + other)
        ctx.say(f"  cargo +{other} check --locked --all-targets  (target {scrub(target)})")
        result = cargo_run(ctx, ["check", "--locked", "--all-targets"], toolchain=other, target_dir=target)
        summary = summarize_cargo(ctx, result)
        facts["also"][other] = {"installed": True, "rustc": info["release"], "ok": summary["ok"],
                                "warnings_unique": summary["warnings_unique"],
                                "warning_kinds": summary["warning_kinds"],
                                "warning_list": summary["warning_list"],
                                "errors": summary.get("errors", [])[:12]}
        if summary.get("foreign_build_script"):
            facts["also"][other]["foreign_build_script"] = summary["foreign_build_script"]
        ctx.say(f"    {'ok' if summary['ok'] else 'FAILED'} in {result['seconds']:.0f}s")
    return facts


# ---------------------------------------------------------------- scripting addition

def signature_summary(f):
    """The parts of a signature the scripting-addition rules care about."""
    if f.get("signed") is False:
        return {"signed": False}
    if not f.get("signed"):
        return {"signed": None, "error": f.get("error")}
    flags = f.get("flags", [])
    return {"signed": True, "adhoc": f.get("signature") == "adhoc" or "adhoc" in flags,
            "runtime": "runtime" in flags or bool(f.get("runtime_version")),
            "team": f.get("team"), "authority": f.get("authority", []), "flags": flags}


def osax_artefact(ctx, path, name):
    """One of build.rs's two scripting-addition binaries, and what `sa load`
    would make of it."""
    if not os.path.exists(path):
        return {"present": False}
    mach = macho_facts(path)
    entry = {"present": True, "size_kib": mach["size_kib"], "archs": lipo_archs(path), "slices": {}}
    for arch, s in sorted(mach["slices"].items()):
        entry["slices"][arch] = {"build": s["build"], "dylibs": s["dylibs"],
                                 "signature": signature_summary(codesign_facts(path, arch))}
    # What `sa load` does to it, done to a copy: ad-hoc, every slice.
    copy_path = os.path.join(ctx.tmp, f"osax-{name}-{len(os.listdir(ctx.tmp))}")
    shutil.copy2(path, copy_path)
    rc, out, err = run(["codesign", "-f", "-s", "-", copy_path], timeout=60)
    entry["install_signed"] = {"ok": rc == 0, "slices": {
        arch: signature_summary(codesign_facts(copy_path, arch)) for arch in (entry["archs"] or [])}}
    return entry


def collect_osax(ctx):
    facts = {}
    header = read(ctx.path("src/osax/common.h")) or ""
    m = re.search(r'#define\s+OSAX_VERSION\s+"([^"]*)"', header)
    facts["version_header"] = m.group(1) if m else None
    rust = read(ctx.path("src/sys/osax.rs")) or ""
    m = re.search(r'pub\s+const\s+OSAX_VERSION\s*:\s*&str\s*=\s*"([^"]*)"', rust)
    facts["version_rust"] = m.group(1) if m else None
    facts["unit_test_present"] = "fn version_matches_the_payload_header" in rust
    # How `sa load` signs what it writes to /Library/ScriptingAdditions: the
    # argument lists of every codesign it spawns.
    facts["install_signing"] = [re.findall(r'"([^"]*)"', m.group(1)) for m in re.finditer(
        r'Command::new\("(?:/usr/bin/)?codesign"\)(.*?);', rust, re.S)]
    src = ctx.path("src", "osax")
    facts["sources"] = sorted(os.listdir(src)) if os.path.isdir(src) else []
    build_rs = read(ctx.path("build.rs")) or ""
    facts["build_rs_archs"] = sorted(set(re.findall(r'"-arch",\s*"([^"]+)"', build_rs)))
    # Compile-time, so the build-script binary carries one checkout's path
    # (see foreign_build_script). std::env::var at run time would not.
    facts["build_rs_bakes_manifest_dir"] = 'env!("CARGO_MANIFEST_DIR")' in code_lines(build_rs)
    if ctx.static or not ctx.out_dir:
        return facts
    artefacts = {name: osax_artefact(ctx, os.path.join(ctx.out_dir, name), name)
                 for name in ("loader", "payload")}
    facts["artefacts"] = artefacts
    rift = ctx.executables.get("rift")
    data = read_bytes(rift) if rift else None
    facts["embedded_in_rift"] = {
        name: bool(data and artefacts[name].get("present") and
                   read_bytes(os.path.join(ctx.out_dir, name)) in data)
        for name in ("loader", "payload")}
    return facts


# ---------------------------------------------------------------- binaries

def help_env():
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "USER", "LANG", "TMPDIR")}
    env.update({"COLUMNS": "100", "LINES": "50", "NO_COLOR": "1", "CLICOLOR": "0",
                "TERM": "dumb", "RUST_BACKTRACE": "0"})
    return env


def help_subcommands(text):
    out, inside = [], False
    for line in (text or "").splitlines():
        if re.match(r"^\S.*:$", line):
            inside = line == "Commands:"
            continue
        if inside:
            if not line.strip():
                inside = False
                continue
            m = re.match(r"^  (\S+)(?:\s{2,}|$)", line)
            if m and m.group(1) != "help":
                out.append(m.group(1))
    return out


def help_tree(binary):
    """Every command path's long help, keyed by the path ("" is the root).

    Asked as `<bin> help <path>` rather than `<bin> <path> --help`. The two
    print the same text, but a `--help` given to a command whose positional
    accepts hyphens is taken as an argument, and that command then runs
    against the live rift. The help subcommand never runs anything.
    """
    texts, calls = {}, [0]

    def walk(path):
        calls[0] += 1
        if calls[0] > HELP_CALL_LIMIT:
            raise RuntimeError(f"more than {HELP_CALL_LIMIT} help calls; is the tree recursive?")
        rc, out, err = run([binary] + (["help"] + path if path else ["--help"]),
                           env=help_env(), timeout=15)
        text = out if rc == 0 else f"(exit {rc})\n{err}"
        texts[" ".join(path)] = "\n".join(l.rstrip() for l in text.rstrip("\n").splitlines())
        if rc == 0:
            for sub in help_subcommands(out):
                walk(path + [sub])

    walk([])
    return texts


def git_version_state(ctx, version):
    """What build.rs will have stamped into RIFT_VERSION, from git as it is now."""
    _, tags, _ = git(ctx, "tag", "--points-at", "HEAD")
    tagged = any(t in (f"v{version}", version) for t in tags.split())
    dirty_rc, _, _ = git(ctx, "diff", "HEAD", "--quiet")
    _, commit, _ = git(ctx, "rev-parse", "--short=12", "HEAD")
    _, names, _ = git(ctx, "diff", "HEAD", "--name-only")
    dirty = dirty_rc != 0
    expected = version if tagged and not dirty else f"{version}+{commit.strip()}{'.dirty' if dirty else ''}"
    return {"expected": expected, "tagged": tagged, "dirty": dirty,
            "dirty_files": sorted(names.split()), "commit12": commit.strip()}


def collect_binaries(ctx):
    facts = {}
    for name in ("rift", "rift-cli"):
        path = ctx.executables.get(name)
        if not path or not os.path.exists(path):
            facts[name] = {"present": False}
            continue
        rc, out, err = run([path, "--version"], env=help_env(), timeout=20)
        mach = macho_facts(path)
        facts[name] = {
            "present": True,
            "version_line": out.strip() if rc == 0 else None,
            "archs": lipo_archs(path),
            "build": {arch: s["build"] for arch, s in mach["slices"].items()},
            "dylibs": sorted(set(d for s in mach["slices"].values() for d in s["dylibs"])),
            "size_kib": mach["size_kib"],
            "info_plist": mach["info_plist"],
        }
    ctx.say("  walking the help trees")
    facts["help"] = {name: help_tree(ctx.executables[name]) for name in ("rift", "rift-cli")
                     if facts[name].get("present")}
    return facts


# ---------------------------------------------------------------- signing on this machine

def keychain_identity(identity):
    rc, out, err = run(["security", "find-identity", "-v", "-p", "codesigning"], timeout=60)
    found = re.findall(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"([^"]+)"', out, re.M)
    # Only the identity the justfile names is recorded: the keychain's other
    # identities are nobody's business in a committed baseline.
    match = [sha for sha, name in found if name == identity]
    return {"listed": rc == 0, "identity_present": bool(match), "identity_sha1": match[0] if match else None}


def certificate_facts(identity, sha1):
    cn = identity
    rc, out, err = run(["security", "find-certificate", "-a", "-Z", "-p", "-c", cn], timeout=60)
    if rc != 0 or not sha1:
        return None
    pem = None
    for block in out.split("SHA-1 hash:")[1:]:
        if block.strip().upper().startswith(sha1):
            m = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", block, re.S)
            pem = m.group(0) if m else None
    if not pem:
        return None
    rc, out, err = run(["openssl", "x509", "-noout", "-enddate", "-subject"], input=pem, timeout=30)
    m = re.search(r"notAfter=(.*)", out)
    team = re.search(r"OU\s*=\s*([A-Z0-9]{10})", out)
    not_after = None
    if m:
        try:
            not_after = time.strftime("%Y-%m-%d", time.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z"))
        except ValueError:
            not_after = m.group(1).strip()
    return {"not_after": not_after, "team": team.group(1) if team else None}


def sign_copy(ctx, source, label, identity, extra=()):
    folder = os.path.join(ctx.tmp, label)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, os.path.basename(source))
    shutil.copy2(source, path)
    rc, out, err = codesign_sign(path, identity, extra)
    if rc != 0:
        reason = "timed out: probably waiting at a keychain prompt" if rc == 124 else \
            (head_lines(err, 3) or [f"exit {rc}"])[-1]
        return path, {"ok": False, "error": scrub(reason, ctx)}
    info = codesign_facts(path)
    vrc, vout, verr = run(["codesign", "--verify", "--strict", "--verbose=2", path], timeout=60)
    return path, {"ok": True, "requirement": designated_requirement(path), "identifier": info.get("identifier"),
                  "team": info.get("team"), "authority": info.get("authority"), "flags": info.get("flags"),
                  "verifies": vrc == 0}


def sign_bundle(ctx, source, label, identity, extra=()):
    """Rift.app assembled around `source` by scripts/bundle-app.sh, the way
    release.yml and `just dev` assemble it, then signed whole."""
    script = ctx.path("scripts", "bundle-app.sh")
    if not os.path.exists(script):
        return None, None
    folder = os.path.join(ctx.tmp, label)
    os.makedirs(folder, exist_ok=True)
    app = os.path.join(folder, "Rift.app")
    rc, out, err = run([script, source, app], timeout=60)
    if rc != 0:
        return app, {"ok": False, "error": scrub((head_lines(err, 3) or [f"exit {rc}"])[-1], ctx)}
    rc, out, err = codesign_sign(app, identity, extra)
    if rc != 0:
        reason = "timed out: probably waiting at a keychain prompt" if rc == 124 else \
            (head_lines(err, 3) or [f"exit {rc}"])[-1]
        return app, {"ok": False, "error": scrub(reason, ctx)}
    info = codesign_facts(app)
    vrc, _, _ = run(["codesign", "--verify", "--strict", "--verbose=2", app], timeout=60)
    executable = os.path.join(app, "Contents", "MacOS", "rift")
    lrc, lout, lerr = run([executable, "--version"], env=help_env(), timeout=20)
    return app, {"ok": True, "requirement": designated_requirement(app), "identifier": info.get("identifier"),
                 "team": info.get("team"), "authority": info.get("authority"), "flags": info.get("flags"),
                 "verifies": vrc == 0, "launches": lrc == 0,
                 "_version_line": lout.strip() if lrc == 0 else scrub(lerr.strip(), ctx)}


def collect_signing(ctx):
    facts = {}
    just = read(ctx.path("justfile")) or ""
    m = JUSTFILE_IDENTITY_RE.search(just)
    facts["justfile_identity"] = m.group(1) if m else None
    facts["_identity_from_env"] = bool(os.environ.get("RIFT_CODESIGN_IDENTITY"))
    identity = os.environ.get("RIFT_CODESIGN_IDENTITY") or facts["justfile_identity"]
    facts["identity"] = identity
    facts["justfile_signing"] = sorted(set(
        re.sub(r"\s+", " ", l.strip()) for l in just.splitlines()
        if re.search(r"\bcodesign\b", l) and not l.strip().startswith("#")))
    facts["justfile_install"] = {
        # Renamed into place: copying over the binary the running rift
        # started from invalidates its code pages and the kernel kills it.
        "renames_into_place": bool(re.search(r'mv -f "\$\(dirname "\$service"\)/\.rift\.new" "\$service"', just)),
        "stages_service_copy": "var/{{formula}}/rift" in just,
        "restarts_loaded_agent": "_agent-label" in just and "service restart" in just,
        # The app layout: a fresh bundle signed whole and renamed in, never the
        # executable replaced inside a signed bundle (that breaks its seal).
        "assembles_bundle": "scripts/bundle-app.sh" in just,
        "swaps_bundle_by_rename": bool(re.search(r'mv "\$stage" "\$keg/Rift\.app"', just)),
        "dev_profile": (re.search(r'^profile\s*:=\s*"([^"]+)"', just, re.M) or [None, None])[1],
    }
    raw = read_bytes(ctx.path("assets", "Info.plist"))
    try:
        plist = plistlib.loads(raw) if raw else {}
    except Exception:
        plist = {"_unreadable": True}
    facts["bundle_identifier"] = plist.get("CFBundleIdentifier")
    facts["info_plist_placeholders"] = sorted(
        k for k, v in plist.items() if isinstance(v, str) and re.search(r"@[A-Z_]+@", v))
    rift_rs = read(ctx.path("src", "bin", "rift.rs")) or ""
    m = re.search(r"embed_info_plist!\((.*?)\);", rift_rs, re.S)
    facts["embedded_plist_source"] = re.sub(r"\s+", " ", m.group(1)).strip() if m else None
    if ctx.static:
        return facts

    facts["keychain"] = keychain_identity(identity) if identity else {"identity_present": False}
    facts["certificate"] = certificate_facts(identity, facts["keychain"].get("identity_sha1")) \
        if facts["keychain"].get("identity_present") else None
    rift = ctx.executables.get("rift")
    cli = ctx.executables.get("rift-cli")
    if not rift or not identity:
        return facts
    facts["linker_signature"] = signature_summary(codesign_facts(rift))
    ctx.say(f"  signing copies with {identity!r}")
    # The way `just dev` signs (justfile `_install`), and the way release.yml
    # does (hardened runtime; no timestamp, which would need the network).
    _, facts["just_dev"] = sign_copy(ctx, rift, "just-dev", identity)
    hardened, facts["release_shape"] = sign_copy(
        ctx, rift, "release-shape", identity, ["--options", "runtime", "--timestamp=none"])
    if facts["release_shape"].get("ok"):
        rc, out, err = run([hardened, "--version"], env=help_env(), timeout=20)
        facts["release_shape"]["launches"] = rc == 0
        # Context only: the version itself is held by the binaries section.
        facts["release_shape"]["_version_line"] = out.strip() if rc == 0 else scrub(err.strip(), ctx)
    if cli:
        _, facts["rift_cli"] = sign_copy(ctx, cli, "just-dev-cli", identity)
    # The app as release.yml ships it: bundled, hardened, signed whole. Its
    # requirement is what every user's Accessibility grant is keyed to.
    _, bundle = sign_bundle(ctx, rift, "release-bundle", identity, ["--options", "runtime", "--timestamp=none"])
    if bundle is not None:
        facts["release_bundle"] = bundle
    return facts


# ---------------------------------------------------------------- versioning

def cargo_package_field(text, field):
    """[package] <field>, the way release.yml's awk reads `version`."""
    inside = False
    for line in text.split("\n"):
        if re.match(r"^\[package\]", line):
            inside = True
            continue
        if re.match(r"^\[", line):
            inside = False
        if inside and re.match(rf"^{re.escape(field)}\s*=", line):
            parts = line.split('"')
            return parts[1] if len(parts) > 1 else None
    return None


def cargo_version_sed(text):
    """sed -n '/^\\[package\\]/,/^\\[/p' | sed -n 's/^version = "\\(.*\\)"/\\1/p' | head -1
    (justfile `_cargo-version` and release.yml's metadata step)."""
    lines, inside = [], False
    for line in text.split("\n"):
        if not inside:
            if re.search(r"^\[package\]", line):
                inside = True
                lines.append(line)
        else:
            lines.append(line)
            if re.search(r"^\[", line):
                inside = False
    for line in lines:
        if re.match(r'^version = "(.*)"', line):
            return re.sub(r'^version = "(.*)"', r"\1", line, count=1)
    return None


def lock_version_awk(text, package="rift-wm"):
    """awk '/^name = "rift-wm"$/ { f = 1; next } f && /^version = / { gsub(/[",]/, "", $3); print $3; exit }'"""
    found = False
    for line in text.split("\n"):
        if line == f'name = "{package}"':
            found = True
            continue
        if found and line.startswith("version = "):
            fields = line.split()
            return re.sub(r'[",]', "", fields[2]) if len(fields) > 2 else ""
    return None


def cargo_profiles(text):
    """[profile.*] tables, as written. The release profile is what CI ships:
    release.yml builds `--release` and says it does not strip, so crash
    reports symbolicate -- which only holds if the profile does not either."""
    out, current = {}, None
    for line in text.split("\n"):
        m = re.match(r"^\[profile\.([A-Za-z0-9_.-]+)\]\s*$", line)
        if m:
            current = m.group(1)
            out[current] = {}
            continue
        if line.startswith("["):
            current = None
        elif current:
            kv = re.match(r"^([A-Za-z0-9_-]+)\s*=\s*(.+?)\s*$", line)
            if kv:
                out[current][kv.group(1)] = kv.group(2).strip('"')
    return out


def release_strips(facts):
    strip = ((facts.get("profiles") or {}).get("release") or {}).get("strip")
    return strip not in (None, "false", "none")


STRIPPED_RELEASE = ("[profile.release] has strip = {strip}, so `cargo build --release` -- what release.yml "
                    "ships -- strips the symbols and debuginfo that `debug = 1` asks for; CHANGELOG.md and "
                    "release.yml's comment both say releases ship unstripped so crash reports symbolicate")


def bre_literal(text):
    # grep's BRE: `.` matches anything, the rest of a version is literal.
    return "".join("." if c == "." else re.escape(c) for c in text)


def changelog_facts(text, version):
    headings = re.findall(r"^## \[([^\]]+)\](.*)$", text, re.M)
    section = None
    if version:
        for name, rest in headings:
            if name == version:
                date = re.search(r"\d{4}-\d{2}-\d{2}", rest)
                section = {"date": date.group(0) if date else None}
    grep_hit = bool(version) and re.search("^## \\[" + bre_literal(version) + "\\]", text, re.M) is not None
    notes = release_notes(text, version) if version else ""
    return {
        "first_section": headings[0][0] if headings else None,
        "versions": [name for name, _ in headings if name != "Unreleased"][:5],
        "subsections": sorted(set(re.findall(r"^### (.+?)\s*$", text, re.M))),
        "section": section, "grep_finds_section": grep_hit,
        "notes": {"lines": len(notes.splitlines()), "sha256": sha256(notes)} if notes else None,
    }


def release_notes(text, version):
    """release.yml: awk from the version's heading to the next `## `, then
    sed '/./,$!d' to drop the blank lines before the first text."""
    heading, capture, out = f"## [{version}]", False, []
    for line in text.split("\n"):
        if line.startswith(heading):
            capture = True
            continue
        if capture and line.startswith("## "):
            break
        if capture:
            out.append(line)
    while out and out[0] == "":
        out.pop(0)
    return "\n".join(out).rstrip("\n") + ("\n" if out else "")


SEMVER = r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$"


def release_agreement(tag, cargo_toml, cargo_lock, changelog):
    """release.yml's checks before it builds anything, run locally: tag, then
    Cargo.toml (both of the workflow's readings), Cargo.lock, CHANGELOG.md."""
    steps = []

    def check(name, ok, message):
        steps.append({"step": name, "ok": bool(ok), "message": message})
        return ok

    if tag.startswith("vv"):
        check("tag", False, f"tag '{tag}' has a doubled 'v' prefix")
        return steps
    if not tag.startswith("v"):
        check("tag", False, f"tag '{tag}' must start with 'v'")
        return steps
    version = tag[1:]
    if not check("tag", re.match(SEMVER, version), f"'{version}' is semver" if re.match(SEMVER, version)
                 else f"'{version}' is not valid semver"):
        return steps
    awk = cargo_package_field(cargo_toml, "version")
    check("Cargo.toml (awk)", awk == version, f"Cargo.toml version {awk}")
    sed = cargo_version_sed(cargo_toml)
    check("Cargo.toml (sed)", sed == version, f"Cargo.toml says {sed}, tag says {version}")
    lock = lock_version_awk(cargo_lock)
    check("Cargo.lock", lock == version, f"Cargo.lock says {lock}, tag says {version}")
    found = re.search("^## \\[" + bre_literal(version) + "\\]", changelog, re.M) is not None
    check("CHANGELOG.md", found, f"'## [{version}]' {'found' if found else 'missing'}")
    return steps


def collect_versioning(ctx):
    cargo_toml = read(ctx.path("Cargo.toml")) or ""
    cargo_lock = read(ctx.path("Cargo.lock")) or ""
    changelog = read(ctx.path("CHANGELOG.md")) or ""
    just = read(ctx.path("justfile")) or ""
    version = cargo_version_sed(cargo_toml)
    facts = {
        "cargo_version": version,
        "cargo_version_awk": cargo_package_field(cargo_toml, "version"),
        "lock_version": lock_version_awk(cargo_lock),
        "semver": bool(version and re.match(SEMVER, version)),
    }
    m = FORK_VERSION_RE.match(version or "")
    facts["fork_suffix"] = {"base": m.group("base"), "n": int(m.group("n"))} if m else None
    # The newest upstream release HEAD contains: what <upstream> in
    # <upstream>-plus.<n> has to say.
    _, merged, _ = git(ctx, "tag", "--merged", "HEAD")
    upstream = [t for t in merged.split() if re.match(r"^v\d+\.\d+\.\d+$", t)]
    upstream.sort(key=lambda t: tuple(int(x) for x in t[1:].split(".")))
    facts["upstream_base"] = upstream[-1][1:] if upstream else None
    facts["changelog"] = changelog_facts(changelog, version)
    tag = f"v{version}"
    rc, _, _ = git(ctx, "rev-parse", "-q", "--verify", f"refs/tags/{tag}")
    tag_facts = {"name": tag, "exists": rc == 0}
    if rc == 0:
        _, kind, _ = git(ctx, "cat-file", "-t", f"refs/tags/{tag}")
        tag_facts["annotated"] = kind.strip() == "tag"
        _, commit, _ = git(ctx, "rev-parse", f"{tag}^{{commit}}")
        arc, _, _ = git(ctx, "merge-base", "--is-ancestor", commit.strip(), "HEAD")
        tag_facts["ancestor_of_head"] = arc == 0
        _, at_tag, _ = git(ctx, "show", f"{tag}:Cargo.toml")
        tag_facts["version_at_tag"] = cargo_version_sed(at_tag)
        _, since, _ = git(ctx, "rev-list", "--count", f"{tag}..HEAD")
        tag_facts["_commits_since"] = int(since.strip() or 0)
    facts["tag"] = tag_facts
    if tag_facts["exists"]:
        facts["state"] = "released" if tag_facts.get("ancestor_of_head") else "tag-elsewhere"
    else:
        facts["state"] = "ready-to-tag" if facts["changelog"]["section"] else "bumped-undocumented"
    facts["release_agreement"] = release_agreement(tag, cargo_toml, cargo_lock, changelog)
    m = re.search(r"^_semver\s*:=\s*'([^']*)'", just, re.M)
    release_yml = read(ctx.path(".github", "workflows", "release.yml")) or ""
    m2 = re.search(r"SEMVER='([^']*)'", release_yml)
    facts["semver_grammar"] = {"justfile": m.group(1) if m else None, "release_yml": m2.group(1) if m2 else None}
    facts["profiles"] = cargo_profiles(cargo_toml)
    _, describe, _ = git(ctx, "describe", "--tags", "--always", "--dirty")
    facts["_describe"] = describe.strip()
    facts["_version_state"] = git_version_state(ctx, version) if version else None
    return facts


# ---------------------------------------------------------------- workflows

def code_lines(text):
    """The text without full-line comments, which quote things they do not do."""
    return "\n".join(l for l in (text or "").splitlines() if not l.strip().startswith("#"))


def shell_commands(script):
    """A shell script with its backslash-continued lines joined, so that one
    command reads as one line."""
    return re.sub(r"\\\n\s*", " ", code_lines(script))


def normalize_triggers(on):
    if on is None:
        return {}
    if isinstance(on, str):
        return {on: {}}
    if isinstance(on, list):
        return {gh_str(e): {} for e in on}
    out = {}
    for event, spec in on.items():
        entry = {}
        if isinstance(spec, dict):
            for key, value in spec.items():
                if key == "inputs" and isinstance(value, dict):
                    entry["inputs"] = sorted(value)
                elif isinstance(value, list):
                    entry[key] = sorted(json.dumps(v, sort_keys=True) if isinstance(v, dict) else gh_str(v)
                                        for v in value)
                elif value is not None:
                    entry[key] = [gh_str(value)]
        elif isinstance(spec, list):
            entry["entries"] = sorted(json.dumps(v, sort_keys=True) for v in spec)
        out[gh_str(event)] = entry
    return out


def _steps(doc):
    for job_id, job in ((doc or {}).get("jobs") or {}).items():
        for step in (job or {}).get("steps") or []:
            if isinstance(step, dict):
                yield job_id, job, step


def _envs(doc):
    yield (doc or {}).get("env") or {}
    for job in ((doc or {}).get("jobs") or {}).values():
        yield (job or {}).get("env") or {}
    for _, _, step in _steps(doc):
        yield step.get("env") or {}


REPO_RE = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"


def repository_refs(doc, code):
    """Every literal owner/repo a workflow names, with how it uses it. Writes
    are what matter: a dispatch, a checkout handed a token, a repo held in an
    env var for a clone-and-push, `gh --repo`."""
    refs = set()
    for _, _, step in _steps(doc):
        uses = step.get("uses") or ""
        with_ = step.get("with") or {}
        repo = with_.get("repository")
        if isinstance(repo, str) and re.match(rf"^{REPO_RE}$", repo):
            if "repository-dispatch" in uses:
                kind = "dispatch"
            elif "checkout" in uses:
                kind = "checkout-with-token" if with_.get("token") else "checkout"
            else:
                kind = f"with:{uses.split('@')[0]}"
            refs.add((repo, kind))
    for env in _envs(doc):
        for key, value in env.items():
            if "REPO" in str(key) and isinstance(value, str) and re.match(rf"^{REPO_RE}$", value):
                refs.add((value, f"env:{key}"))
    for m in re.finditer(rf"github\.com[/:]({REPO_RE}?)(?:\.git)?(?=[\s\"'/)]|$)", code):
        refs.add((m.group(1), "url"))
    for m in re.finditer(rf"--repo[=\s]+[\"']?({REPO_RE})", code):
        refs.add((m.group(1), "gh --repo"))
    for m in re.finditer(rf"\b([A-Z_]*REPO[A-Z_]*)=[\"']?({REPO_RE})[\"']?", code):
        refs.add((m.group(2), f"env:{m.group(1)}"))
    return sorted(refs)


def is_write(kind):
    return kind in ("dispatch", "checkout-with-token", "gh --repo") or kind.startswith("env:")


def workflow_facts(text, doc, error):
    code = code_lines(text)
    doc = doc if isinstance(doc, dict) else {}
    jobs = doc.get("jobs") or {}
    actions = set()
    for job in jobs.values():
        if isinstance(job, dict) and job.get("uses"):
            actions.add(gh_str(job["uses"]))
    for _, _, step in _steps(doc):
        if step.get("uses"):
            actions.add(gh_str(step["uses"]))
    runs = "\n".join(gh_str(step.get("run")) for _, _, step in _steps(doc) if step.get("run"))
    refs = repository_refs(doc, code)
    return {
        "sha256": sha256(text),
        "parse_error": error,
        "name": doc.get("name"),
        "triggers": normalize_triggers(doc.get("on")),
        "permissions": doc.get("permissions"),
        "runs_on": {job_id: gh_str((job or {}).get("runs-on")) for job_id, job in jobs.items()},
        "actions": sorted(actions),
        "secrets": sorted(set(re.findall(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)", code))),
        "vars": sorted(set(re.findall(r"vars\.([A-Za-z_][A-Za-z0-9_]*)", code))),
        "repositories": [f"{repo} ({kind})" for repo, kind in refs],
        "pushes": {"commits": bool(re.search(r"git\s+(-C\s+\S+\s+)?push\b", runs)),
                   "tags": bool(re.search(r"git\s+tag\b", runs) and re.search(r"git\s+(-C\s+\S+\s+)?push\b", runs))},
        "cargo": sorted(set(re.sub(r"\s+", " ", m.group(0)).strip()
                            for m in re.finditer(r"(?<![\w-])cargo\s+(?:\+\S+\s+)?[a-z][^\n|;&]*", runs))),
    }


def find_hazards(files, docs, release_name):
    """Workflow shapes this fork has already paid for. Each is reported as a
    regression the first time it appears; one the baseline carries is
    `standing` and printed on every run."""
    out = []
    for name, facts in sorted(files.items()):
        for ref in facts["repositories"]:
            repo, kind = re.match(r"^(\S+) \((.*)\)$", ref).groups()
            owner = repo.split("/")[0]
            if is_write(kind) and owner != FORK_OWNER:
                out.append({"file": name, "kind": "upstream-infra" if owner == UPSTREAM_OWNER else "external-write",
                            "detail": f"{kind} -> {repo}"})
        push = facts["triggers"].get("push")
        if facts["pushes"]["tags"] and push is not None and push.get("branches"):
            where = ", ".join(push.get("branches", []))
            paths = ", ".join(push.get("paths", [])) or "any file"
            out.append({"file": name, "kind": "auto-tag",
                        "detail": f"creates and pushes a tag on a push to {where} that changes {paths}"})
    if release_name and release_name in files:
        for job, runner in files[release_name]["runs_on"].items():
            if runner.endswith("-latest"):
                out.append({"file": release_name, "kind": "unpinned-runner",
                            "detail": f"job {job} runs on {runner}; the linked SDK then moves on its own"})
    return sorted(out, key=lambda h: (h["file"], h["kind"], h["detail"]))


def pick_release_workflow(docs):
    candidates = [name for name, (text, doc) in docs.items()
                  if re.search(r"(?:^|[\s;|&(])codesign\s", code_lines(text))]
    if "release.yml" in candidates or (not candidates and "release.yml" in docs):
        return "release.yml"
    return candidates[0] if candidates else None


def asset_names(text, doc):
    env = {k: gh_str(v) for k, v in ((doc or {}).get("env") or {}).items() if "${{" not in gh_str(v)}
    names = set()
    for m in re.finditer(r"\b[A-Z_]*ASSET[A-Z_]*=\"?([\w.${}-]*\.tar\.gz)", code_lines(text)):
        value = m.group(1)
        value = re.sub(r"\$\{(\w+)\}", lambda v: env.get(v.group(1), v.group(0)), value)
        names.add(value)
    return sorted(names)


SIGNING_MODES = [None, "adhoc", "signed", "notarized", "bogus"]
SANDBOX_TOOLS = ("sed", "awk", "grep", "head", "tail", "cut", "tr", "cat", "wc", "sort", "uniq",
                 "basename", "dirname", "env", "true", "false", "printf", "test")
# Never executed in the emulation, whatever the step is for.
UNSAFE_COMMANDS = re.compile(
    r"(?:^|[\s;|&(`])(cargo|rustup|gh|git|curl|wget|xcrun|xcodebuild|security|sudo|ruby|perl|python3?|"
    r"brew|tar|ditto|lipo|openssl|shasum|rm|mv|cp|ln|chmod|chown|mkdir|strip|plutil|otool|ssh|scp|"
    r"rsync|npm|npx|docker|killall|launchctl|osascript)(?=\s|$|;)", re.M)


def step_kind(script):
    code = code_lines(script)
    if re.search(r"(?:^|[\s;|&(])codesign\s", code):
        return "codesign"
    if "MACOS_SIGNING" in code or ("mode=" in code and "GITHUB_OUTPUT" in code):
        return "mode"
    if re.search(r"Cargo\.(toml|lock)|CHANGELOG\.md|RELEASE_TAG|SEMVER", code):
        return "metadata"
    return None


def parse_github_file(text):
    out, lines, i = {}, (text or "").split("\n"), 0
    while i < len(lines):
        m = re.match(r"^([^=<]+)<<(.+)$", lines[i])
        if m:
            key, delim, i, values = m.group(1), m.group(2), i + 1, []
            while i < len(lines) and lines[i] != delim:
                values.append(lines[i])
                i += 1
            out[key] = "\n".join(values)
        elif "=" in lines[i]:
            key, _, value = lines[i].partition("=")
            out[key] = value
        i += 1
    return out


def signing_op(args):
    identity, runtime, timestamp, identifier, signing, i = None, False, "default", None, False, 0
    while i < len(args):
        a = args[i]
        if a in ("--sign", "-s") and i + 1 < len(args):
            identity, signing, i = args[i + 1], True, i + 2
            continue
        if a in ("--options", "-o") and i + 1 < len(args):
            runtime, i = runtime or "runtime" in args[i + 1], i + 2
            continue
        if a in ("--identifier", "-i") and i + 1 < len(args):
            identifier, i = args[i + 1], i + 2
            continue
        if a.startswith("--sign="):
            identity, signing = a.split("=", 1)[1], True
        elif a.startswith("--options="):
            runtime = runtime or "runtime" in a
        elif a == "--timestamp":
            timestamp = "secure"
        elif a.startswith("--timestamp="):
            timestamp = a.split("=", 1)[1] or "secure"
        i += 1
    if not signing:
        return None
    m = re.match(r"^<secret:(\w+)>$", identity or "")
    kind = "adhoc" if identity == "-" else f"secret:{m.group(1)}" if m else "literal" if identity else "empty"
    return {"target": args[-1] if args else None, "identity": kind, "runtime": runtime,
            "timestamp": timestamp, "identifier": identifier}


class Sandbox:
    """A throwaway runner: a PATH of a few text tools and a codesign that only
    writes its arguments down, a work tree holding the files release.yml
    reads, and nothing else. A command a step needs and this does not have
    fails the step with 127, which is the worst a step can do here."""

    def __init__(self, ctx, label):
        self.base = os.path.join(ctx.tmp, label)
        self.bin = os.path.join(self.base, "bin")
        self.work = os.path.join(self.base, "work")
        self.home = os.path.join(self.base, "home")
        self.runner_temp = os.path.join(self.base, "runner-temp")
        for d in (self.bin, os.path.join(self.work, "dist", "Rift.app"), self.home, self.runner_temp):
            os.makedirs(d, exist_ok=True)
        for tool in SANDBOX_TOOLS:
            source = shutil.which(tool, path="/usr/bin:/bin")
            if source:
                os.symlink(source, os.path.join(self.bin, tool))
        self.log = os.path.join(self.base, "codesign.log")
        open(self.log, "w").close()
        stub = os.path.join(self.bin, "codesign")
        with open(stub, "w") as f:
            f.write(f"#!/bin/bash\nprintf '%s\\037' \"$@\" >> '{self.log}'\nprintf '\\036' >> '{self.log}'\nexit 0\n")
        os.chmod(stub, 0o755)
        for name in ("Cargo.toml", "Cargo.lock", "CHANGELOG.md", "rift.default.toml"):
            if os.path.exists(ctx.path(name)):
                shutil.copy2(ctx.path(name), os.path.join(self.work, name))
        for name in ("rift", "rift-cli"):
            open(os.path.join(self.work, "dist", name), "w").close()
        self.count = 0

    def execute(self, script, env):
        self.count += 1
        files = {key: os.path.join(self.base, f"{key.lower()}-{self.count}")
                 for key in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY")}
        for path in files.values():
            open(path, "w").close()
        path = os.path.join(self.base, f"step-{self.count}.sh")
        with open(path, "w") as f:
            f.write(script)
        full = {k: v for k, v in env.items() if k not in ("PATH", "HOME")}
        full.update(files)
        full.update({"PATH": self.bin, "HOME": self.home, "LC_ALL": "C", "RUNNER_TEMP": self.runner_temp,
                     "GITHUB_WORKSPACE": self.work, "CI": "true"})
        logged = os.path.getsize(self.log)
        rc, out, err = run(["/bin/bash", "--noprofile", "--norc", "-e", path], cwd=self.work, env=full, timeout=30)
        with open(self.log, encoding="utf-8", errors="replace") as f:
            f.seek(logged)
            records = f.read().split("\x1e")
        ops = [op for op in (signing_op(r.split("\x1f")[:-1]) for r in records if r) if op]
        return (rc, out, err, parse_github_file(read(files["GITHUB_OUTPUT"])),
                parse_github_file(read(files["GITHUB_ENV"])), ops)


def emulate_workflow(ctx, doc, mode, with_secrets, secret_names, tag, label):
    """Walk a release workflow the way Actions would for one MACOS_SIGNING
    value, with every secret it names set or none of them. Steps that decide
    the signature run for real in a sandbox; the rest are assumed to work."""
    triggers = normalize_triggers(doc.get("on"))
    if (triggers.get("push") or {}).get("tags"):
        event = "push"
    elif "release" in triggers:
        event = "release"
    else:
        event = "workflow_dispatch" if "workflow_dispatch" in triggers else next(iter(triggers), "push")
    secrets = TrackingDict({n: f"<secret:{n}>" for n in secret_names} if with_secrets else {}, default="")
    secrets["GITHUB_TOKEN"] = "<secret:GITHUB_TOKEN>"
    contexts = {
        "github": {"event_name": event, "ref_name": tag, "ref": f"refs/tags/{tag}",
                   "repository": f"{FORK_OWNER}/rift-plus", "repository_owner": FORK_OWNER,
                   "sha": "0" * 40, "token": "<secret:GITHUB_TOKEN>", "actor": "harness",
                   "event": {"release": {"tag_name": tag}, "before": "0" * 40}},
        "inputs": TrackingDict({"tag": tag} if event == "workflow_dispatch" else {}, default=None),
        "vars": TrackingDict({"MACOS_SIGNING": mode} if mode is not None else {}, default=""),
        "secrets": secrets, "env": {}, "steps": {}, "matrix": {}, "job": {}, "needs": {}, "strategy": {},
        "runner": {"temp": "<runner-temp>", "os": "macOS", "arch": "ARM64"},
    }
    box = Sandbox(ctx, label)
    contexts["runner"]["temp"] = box.runner_temp
    record = {"outcome": "ok", "ran": [], "signed": [], "notarized": False, "emulated": [],
              "not_emulated": [], "condition_secret_reads": []}
    jobs = doc.get("jobs") or {}
    try:
        wf_env = {}
        contexts["env"] = wf_env
        for key, value in (doc.get("env") or {}).items():
            wf_env[key] = gh_str(gh_interpolate(value, contexts))
        for job_id, job in jobs.items():
            matrix = ((job or {}).get("strategy") or {}).get("matrix") or {}
            contexts["matrix"] = {k: (v[0] if isinstance(v, list) and v else v)
                                  for k, v in matrix.items() if k not in ("include", "exclude")}
            contexts["steps"] = {}
            job_env = dict(wf_env)
            contexts["env"] = job_env
            for key, value in ((job or {}).get("env") or {}).items():
                job_env[key] = gh_str(gh_interpolate(value, contexts))
            if (job or {}).get("if") is not None and not gh_condition(job["if"], contexts, True):
                continue
            status_ok = True
            for n, step in enumerate((job or {}).get("steps") or []):
                name = step.get("name") or step.get("uses") or f"step {n + 1}"
                where = f"{job_id}/{name}" if len(jobs) > 1 else name
                before = set(secrets.reads)
                runs = gh_condition(step.get("if"), contexts, status_ok)
                if secrets.reads - before:
                    record["condition_secret_reads"].append(f"{where}: {', '.join(sorted(secrets.reads - before))}")
                if not runs:
                    continue
                step_env = dict(job_env)
                for key, value in (step.get("env") or {}).items():
                    step_env[key] = gh_str(gh_interpolate(value, contexts))
                record["ran"].append(where)
                outputs = {}
                if step.get("uses"):
                    for value in (step.get("with") or {}).values():
                        gh_interpolate(gh_str(value), contexts)
                elif step.get("run"):
                    script = gh_interpolate(step["run"], contexts)
                    if "notarytool" in script:
                        record["notarized"] = True
                    kind = step_kind(script)
                    unsafe = sorted(set(m.group(1) for m in UNSAFE_COMMANDS.finditer(code_lines(script))))
                    if kind and not unsafe:
                        rc, out, err, outputs, exported, ops = box.execute(script, step_env)
                        record["emulated"].append(where)
                        record["signed"].extend(ops)
                        job_env.update(exported)
                        if rc != 0:
                            status_ok = False
                            last = (head_lines(err, 50) or head_lines(out, 50) or [f"exit {rc}"])[-1]
                            if record["outcome"] == "ok":
                                record["outcome"] = f"failed at '{where}': {scrub(last, ctx)}"
                    elif kind in ("codesign", "mode"):
                        record["not_emulated"].append(f"{where} (needs {', '.join(unsafe)})")
                if step.get("id"):
                    contexts["steps"][step["id"]] = {"outputs": TrackingDict(outputs, default=""),
                                                     "outcome": "success", "conclusion": "success"}
    except ExprError as error:
        record["outcome"] = f"could not evaluate an expression: {error}"
    record["secrets_read"] = sorted(secrets.reads - {"GITHUB_TOKEN"})
    return record


def decision_table(ctx, doc, text, tag):
    names = sorted(set(re.findall(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)", text)) - {"GITHUB_TOKEN"})
    table = {}
    for mode in SIGNING_MODES:
        for with_secrets in (True, False):
            key = f"{mode or 'unset'}/{'secrets' if with_secrets else 'no-secrets'}"
            table[key] = emulate_workflow(ctx, doc, mode, with_secrets, names, tag,
                                          f"emulate-{key.replace('/', '-')}")
    return table


def release_facts(ctx, name, text, doc, tag):
    code = code_lines(text)
    doc = doc or {}
    runs = [gh_str(step.get("run")) for _, _, step in _steps(doc) if step.get("run")]
    lines = sorted(set(re.sub(r"\s+", " ", l.strip()) for script in runs for l in shell_commands(script).splitlines()
                       if re.search(r"(?:^|[\s;|&(])codesign\s", l)))
    signs = [l for l in lines if re.search(r"--sign\b|\s-s\s|\$\{sign\[@\]\}", l)]
    tar = re.search(r"tar\s+-C\s+dist\s+-czf\s+\"?\$\{?ASSET\}?\"?\s+([^\n&|;]+)", code)
    targets = set(re.findall(r"--target[ =]\"?([\w.-]+-apple-darwin)", code))
    for _, job, _ in _steps(doc):
        for value in (((job or {}).get("strategy") or {}).get("matrix") or {}).get("target") or []:
            targets.add(gh_str(value))
    signing_steps = {}
    for job_id, job, step in _steps(doc):
        blob = json.dumps(step, sort_keys=True)
        if re.search(r"codesign|MACOS_SIGNING|notarytool|import-codesign-certs|security import", blob):
            signing_steps[step.get("name") or step.get("uses") or "?"] = {
                "if": step.get("if"), "env": step.get("env"), "uses": step.get("uses"),
                "run": step.get("run"), "sha256": sha256(blob)}
    return {
        "workflow": name,
        "mode_from_vars": "vars.MACOS_SIGNING" in code,
        "modes_accepted": sorted(re.search(r'case\s+"\$MODE"\s+in\s*\n\s*([\w|]+)\)', code).group(1).split("|"))
        if re.search(r'case\s+"\$MODE"\s+in\s*\n\s*([\w|]+)\)', code) else None,
        "codesign_lines": lines,
        "hardened_runtime": bool(signs) and all(re.search(r"--options[ =]runtime|-o runtime", l) for l in signs),
        "identifier_override": sorted(set(re.findall(r"--identifier[ =]([^\s\"']+)", " ".join(lines)))),
        "runs_on": {job_id: gh_str((job or {}).get("runs-on")) for job_id, job in (doc.get("jobs") or {}).items()},
        "targets": sorted(targets),
        "universal": "lipo -create" in code,
        "stripped": bool(re.search(r"(?:^|\s)strip\s", code)),
        "archive_members": tar.group(1).split() if tar else None,
        "bundles_app": "scripts/bundle-app.sh" in code,
        "draft": any("action-gh-release" in gh_str(step.get("uses")) and
                     gh_str((step.get("with") or {}).get("draft")) == "true" for _, _, step in _steps(doc)),
        "notes_from_changelog": "CHANGELOG.md" in code,
        "developer_dir": gh_str((doc.get("env") or {}).get("DEVELOPER_DIR")) or None,
        "signing_steps": signing_steps,
        "decision_table": decision_table(ctx, doc, text, tag),
    }


def collect_workflows(ctx):
    facts = {"files": {}, "github_other": {}}
    folder = ctx.path(".github", "workflows")
    docs = {}
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith((".yml", ".yaml")):
            continue
        text = read(os.path.join(folder, name)) or ""
        try:
            (doc, duplicates), error = yaml_load_checked(text), None
        except YamlError as e:
            doc, duplicates, error = None, [], str(e)
        docs[name] = (text, doc)
        facts["files"][name] = workflow_facts(text, doc, error)
        facts["files"][name]["duplicate_keys"] = duplicates
    for dirpath, _, filenames in os.walk(ctx.path(".github")):
        rel_dir = os.path.relpath(dirpath, ctx.path(".github"))
        if rel_dir.split(os.sep)[0] == "workflows":
            continue
        for filename in filenames:
            rel = os.path.normpath(os.path.join(rel_dir, filename))
            facts["github_other"][rel] = sha256(read_bytes(os.path.join(dirpath, filename)) or b"")
    release = pick_release_workflow(docs)
    facts["release_workflow"] = release
    version = cargo_version_sed(read(ctx.path("Cargo.toml")) or "") or "0.0.0"
    facts["release"] = release_facts(ctx, release, docs[release][0], docs[release][1], f"v{version}") \
        if release and isinstance(docs[release][1], dict) else None
    facts["assets"] = {name: asset_names(text, doc) for name, (text, doc) in docs.items()
                       if asset_names(text, doc)}
    facts["hazards"] = find_hazards(facts["files"], docs, release)
    return facts


# ---------------------------------------------------------------- hygiene

FMT_INVOCATION = re.compile(
    r"(?:^|[|;&(]\s*|\bxargs\s+(?:-\S+\s+)*|\bthen\s+|\bdo\s+)(cargo\s+(?:\+\S+\s+)?fmt\b[^|;&]*|rustfmt\b[^|;&]*)")


def fmt_invocations(text):
    out = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for m in FMT_INVOCATION.finditer(stripped):
            out.append(re.sub(r"\s+", " ", m.group(1)).strip())
    return out


_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)|^\s*\[[^\]]+\]:\s*(\S+)", re.M)


def heading_slug(heading):
    slug = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return slug.replace(" ", "-")


def md_anchors(text):
    anchors, fence = set(), False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if not fence:
            m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", line)
            if m:
                anchors.add(heading_slug(m.group(2)))
            for a in re.findall(r'<a\s+(?:name|id)="([^"]+)"', line):
                anchors.add(a)
    return anchors


def md_links(text):
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = re.sub(r"`[^`\n]*`", "", text)
    return [m.group(1) or m.group(2) for m in _LINK_RE.finditer(text)]


def check_links(root, files):
    broken, targets = [], {}
    for rel in files:
        text = read(os.path.join(root, rel))
        if text is None:
            continue
        for target in md_links(text):
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) or target.startswith("<"):
                continue
            path, _, fragment = target.partition("#")
            resolved = os.path.normpath(os.path.join(os.path.dirname(rel), path)) if path else rel
            targets.setdefault(resolved, set()).add(rel)
            full = os.path.join(root, resolved)
            if not os.path.exists(full):
                broken.append(f"{rel}: {target} (no such file)")
            elif fragment and resolved.endswith(".md") and fragment not in md_anchors(read(full) or ""):
                broken.append(f"{rel}: {target} (no such heading)")
    return sorted(set(broken)), targets


def tracked_files(ctx, *paths):
    rc, out, _ = git(ctx, "ls-files", "--", *paths)
    return sorted(out.split("\n")[:-1]) if rc == 0 else []


def collect_hygiene(ctx):
    just = read(ctx.path("justfile")) or ""
    workflows = {}
    folder = ctx.path(".github", "workflows")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if name.endswith((".yml", ".yaml")):
            workflows[name] = read(os.path.join(folder, name)) or ""
    fmt = {"justfile": fmt_invocations(just)}
    for name, text in workflows.items():
        try:
            doc = yaml_load(text)
            scripts = [gh_str(step.get("run")) for _, _, step in _steps(doc if isinstance(doc, dict) else {})
                       if step.get("run")]
        except YamlError:
            scripts = [text]  # unreadable YAML: scan it raw rather than not at all
        found = [inv for script in scripts for inv in fmt_invocations(shell_commands(script))]
        if found:
            fmt[f".github/workflows/{name}"] = found
    test_yml = workflows.get("test.yml", "")
    subtraction = {
        "justfile": {"no_merges": "--no-merges" in just, "not_upstream": "--not --remotes=upstream" in just},
        "test.yml": {"no_merges": "--no-merges" in test_yml, "not_upstream": "--not --remotes=upstream" in test_yml},
    }
    # Whether the gate can see through `git cherry-pick -x`: a pick has a new
    # hash, so only its trailer says upstream already carries it.
    trailers = {"justfile": "cherry picked from" in just, "test.yml": "cherry picked from" in test_yml}
    license_text = read(ctx.path("src", "osax", "LICENSE-yabai"))
    readme = read(ctx.path("README.md")) or ""
    # Tracked files only: the checkout is shared, and a document someone is
    # still writing in docs/ is not the tree's.
    docs = [d for d in tracked_files(ctx, "docs") if os.path.exists(ctx.path(d))]
    md_files = ["README.md", "AGENTS.md", "CONTRIBUTING.md"] + [d for d in docs if d.endswith(".md")]
    broken, targets = check_links(ctx.root, md_files)
    linked = set(targets)
    orphans = sorted(d for d in docs if d.endswith(".md") and d not in linked)
    return {
        "fmt_invocations": fmt,
        "upstream_subtraction": subtraction,
        "cherry_pick_trailers": trailers,
        "rustfmt_toml_sha256": sha256(read(ctx.path("rustfmt.toml")) or ""),
        "license_yabai": {"present": license_text is not None,
                          "mit": bool(license_text and "Permission is hereby granted" in license_text),
                          "sha256": sha256(license_text) if license_text else None},
        "readme": {"bytes": len(readme.encode()), "lines": len(readme.splitlines()),
                   "install_line": "brew install performave/tap/rift-plus" in readme,
                   "links": sorted(t for t in md_links(readme) if not re.match(r"^[a-z]+:", t))},
        "broken_links": broken,
        "orphan_docs": orphans,
        "docs": docs,
    }


# ---------------------------------------------------------------- rules
#
# What has to hold whatever the baseline says. Each failure is a regression
# (or `error` when the thing could not be measured); comparisons against the
# baseline come after, in the next part.

def _toolchain_rules(cur, f, ctx):
    t = cur["toolchain"]
    rustc = t.get("rustc") or {}
    if rustc.get("error"):
        f.add("error", "toolchain.rustc", f"rustc {t.get('toolchain')} is not usable: {rustc['error']}")
    wanted = t.get("rust_version")
    if wanted and rustc.get("release") and _semver_key(rustc["release"]) < _semver_key(wanted):
        f.add("review", "toolchain.rust-version",
              f"Cargo.toml asks for rust-version {wanted}; this run uses rustc {rustc['release']}"
              f" (rerun with --toolchain {wanted})")
    m = re.match(r"ld-(\d+)", t.get("ld") or "")
    sdks = [x for x in ((t.get("sdk_xcrun") or {}).get("version"), (t.get("sdk_developer_dir") or {}).get("version")) if x]
    if m and int(m.group(1)) < 10000 and any(_semver_key(v) >= (27,) for v in sdks):
        f.add("review", "toolchain.arm64e-x1",
              f"SDK {', '.join(sdks)} declares the arm64e.x1 architecture, which {t['ld']} cannot parse: "
              "every link then fails in the scripting-addition payload ('tapi error: malformed file'). "
              "Xcode 27's linker reads it; SDKROOT=<CLT>/MacOSX26.sdk is the stopgap, at the price of an sdk 26 stamp")


def _semver_key(text):
    return tuple(int(x) for x in re.findall(r"\d+", text or "")[:3])


def _build_rules(cur, f, ctx):
    b = cur["build"]
    hint = ""
    errors = "\n".join((b.get("check") or {}).get("errors") or [])
    if re.search(r"unstable library feature|requires rustc|rust-version|is not yet stable|try_update", errors):
        hint = " -- this looks like a toolchain that is too old; rerun with --toolchain 1.100.0"
    labels = {"check": "cargo check --locked --all-targets", "release_fast": "cargo build --profile release-fast --bins",
              "x86_64": "cargo check --bins --target x86_64-apple-darwin (release.yml builds it)"}
    for key, label in labels.items():
        step = b.get(key) or {}
        if step.get("skipped"):
            f.add("review", f"build.{key}", f"not checked: {step['skipped']} "
                  f"(rustup target add x86_64-apple-darwin --toolchain {b.get('toolchain')})")
        elif not step.get("ok") and step.get("foreign_build_script"):
            f.add("error", f"build.{key}", f"{label} ran a build script compiled in another checkout "
                  f"({step['foreign_build_script']}) that shares this target directory; `touch build.rs` "
                  "rebuilds it, or measure with --worktree")
        elif not step.get("ok"):
            f.add("regression", f"build.{key}", f"{label} fails on rustc {b.get('rustc')}{hint if key != 'x86_64' else ''}",
                  "\n".join(step.get("errors") or []))
    rf = b.get("release_fast") or {}
    if rf.get("ok"):
        missing = sorted({"rift", "rift-cli"} - set(rf.get("executables") or []))
        if missing:
            f.add("regression", "build.executables", f"the release-fast build produced no {', '.join(missing)}")
        if not rf.get("out_dir_found"):
            f.add("error", "build.out-dir", "cargo reported no OUT_DIR for rift-wm's build script; "
                  "the scripting addition could not be inspected")
    test = b.get("osax_unit_test") or {}
    if not test.get("ok") and test.get("foreign_build_script"):
        f.add("error", "build.osax-unit-test", f"{OSAX_UNIT_TEST} could not build: a build script compiled in "
              f"another checkout ({test['foreign_build_script']}) was reused; `touch build.rs`, or --worktree")
    elif not test.get("ok"):
        f.add("regression", "build.osax-unit-test",
              f"{OSAX_UNIT_TEST} did not pass ({test.get('ran', 0)} test ran)"
              + (" -- renamed or removed?" if not test.get("ran") else ""), "\n".join(test.get("output") or []))


def _osax_rules(cur, f, ctx):
    o = cur["osax"]
    header, rust = o.get("version_header"), o.get("version_rust")
    if not header or not rust:
        f.add("regression", "osax.version-missing",
              f"OSAX_VERSION not found (src/osax/common.h: {header!r}, src/sys/osax.rs: {rust!r})")
    elif header != rust:
        f.add("regression", "osax.version-agreement",
              f"OSAX_VERSION disagrees: src/osax/common.h says {header}, src/sys/osax.rs says {rust}; "
              "`sa load` would keep restarting Dock over a payload it thinks is stale")
    if not o.get("unit_test_present"):
        f.add("review", "osax.unit-test", f"{OSAX_UNIT_TEST} is gone from src/sys/osax.rs; only this harness "
              "still checks the two OSAX_VERSIONs agree")
    calls = o.get("install_signing") or []
    bad = [c for c in calls if not any(c[i:i + 2] == ["-s", "-"] for i in range(len(c)))
           or any(a in ("-o", "--options") or "runtime" in a for a in c)]
    if not calls or bad:
        f.add("regression", "osax.install-signing",
              "src/sys/osax.rs no longer signs the loader and payload ad-hoc only "
              f"({'no codesign call found' if not calls else bad}); they run inside Dock, which refuses "
              "a hardened-runtime or certificate signature from another team")
    missing = sorted({"payload.m", "loader.m", "common.h", "LICENSE-yabai"} - set(o.get("sources") or []))
    if missing:
        f.add("regression", "osax.sources", f"src/osax/ is missing {', '.join(missing)}")
    if "arm64e" not in (o.get("build_rs_archs") or []):
        f.add("regression", "osax.build-archs",
              f"build.rs no longer builds the scripting addition for arm64e ({o.get('build_rs_archs')}); "
              "Dock is arm64e on Apple silicon")
    for name, a in sorted((o.get("artefacts") or {}).items()):
        _artefact_rules(name, a, f)
    for name, embedded in sorted((o.get("embedded_in_rift") or {}).items()):
        if not embedded:
            f.add("regression", "osax.embedded", f"the built {name} is not embedded in target rift; "
                  "`sa load` would write out something else")


def _artefact_rules(name, a, f):
    if not a.get("present"):
        f.add("regression", "osax.artefact-missing", f"build.rs produced no {name} in OUT_DIR")
        return
    archs = a.get("archs") or []
    if "arm64e" not in archs or "x86_64" not in archs:
        f.add("regression", "osax.artefact-arch", f"{name} is {', '.join(archs) or 'no architecture'}; "
              "it has to be fat x86_64 + arm64e to load into Dock")
    for arch, s in sorted((a.get("slices") or {}).items()):
        sig = s.get("signature") or {}
        if sig.get("signed") and (not sig.get("adhoc") or sig.get("runtime") or sig.get("team") or sig.get("authority")):
            f.add("regression", "osax.artefact-signature",
                  f"{name} ({arch}) is not ad-hoc only: {json.dumps(sig, sort_keys=True)}")
    signed = a.get("install_signed") or {}
    bad = [arch for arch, sig in sorted((signed.get("slices") or {}).items())
           if not (sig.get("signed") and sig.get("adhoc") and not sig.get("runtime"))]
    if not signed.get("ok") or bad:
        f.add("regression", "osax.install-signed",
              f"`codesign -f -s -` (what sa load does) on a copy of {name} did not leave an ad-hoc "
              f"signature on every slice ({', '.join(bad) or 'codesign failed'})")


def _parse_version_line(line):
    m = VERSION_LINE_RE.match(line or "")
    return m.groupdict() if m else None


def _binaries_rules(cur, f, ctx):
    b = cur["binaries"]
    versioning = cur.get("versioning") or {}
    state = versioning.get("_version_state") or {}
    cargo_version = versioning.get("cargo_version")
    lines = {}
    for name in ("rift", "rift-cli"):
        entry = b.get(name) or {}
        if not entry.get("present"):
            f.add("regression", "binaries.missing", f"no built {name} to measure")
            continue
        parsed = _parse_version_line(entry.get("version_line"))
        lines[name] = entry.get("version_line")
        if not parsed or parsed["bin"] != name:
            f.add("regression", "binaries.version-format",
                  f"{name} --version printed {entry.get('version_line')!r}; expected '{name} <version>[+<12 hex>[.dirty]]'")
            continue
        if not FORK_VERSION_RE.match(parsed["version"]):
            f.add("regression", "binaries.version-format",
                  f"{name} --version says {parsed['version']!r}, which lacks the fork suffix <upstream>-plus.<n>")
        if cargo_version and parsed["version"] != cargo_version:
            f.add("regression", "binaries.version-agreement",
                  f"{name} --version says {parsed['version']}, Cargo.toml says {cargo_version}")
        built = parsed["version"] + (f"+{parsed['hash']}" if parsed["hash"] else "") + (parsed["dirty"] or "")
        expected = state.get("expected")
        if expected and built != expected:
            outside = [p for p in state.get("dirty_files", []) if not p.startswith(BUILD_RS_WATCHES)]
            stale = (built + ".dirty" == expected or expected + ".dirty" == built) and \
                outside == state.get("dirty_files", [])
            f.add("review" if stale else "regression", "binaries.version-agreement",
                  f"{name} --version says {built}, but build.rs on this tree gives {expected}"
                  + (" -- the only dirty files are ones build.rs does not watch, so it never reran; "
                     "touch build.rs and rebuild" if stale else ""))
    if lines.get("rift") and lines.get("rift-cli") and \
            lines["rift"].split(" ", 1)[-1] != lines["rift-cli"].split(" ", 1)[-1]:
        f.add("regression", "binaries.version-agreement", f"rift says {lines['rift']!r}, rift-cli says {lines['rift-cli']!r}")
    help_ = b.get("help") or {}
    for name, tree in sorted(help_.items()):
        broken = sorted(path for path, text in tree.items() if text.startswith("(exit"))
        if broken:
            f.add("regression", "binaries.help-error", f"`{name} help` fails for {', '.join(repr(p) for p in broken[:5])}")
    if "rift" in help_ and "rift-cli" in help_:
        _alias_rules(help_["rift"], help_["rift-cli"], f)
    plist = (b.get("rift") or {}).get("info_plist")
    bundle = (cur.get("signing") or {}).get("bundle_identifier")
    if (b.get("rift") or {}).get("present"):
        if not plist:
            f.add("regression", "binaries.info-plist", "target rift embeds no Info.plist; codesign then has no "
                  "bundle identifier to put in the designated requirement")
        else:
            if bundle and plist.get("CFBundleIdentifier") != bundle:
                f.add("regression", "binaries.info-plist",
                      f"target rift embeds CFBundleIdentifier {plist.get('CFBundleIdentifier')!r}, "
                      f"assets/Info.plist says {bundle!r}")
            placeholders = sorted(k for k, v in plist.items() if isinstance(v, str) and re.search(r"@[A-Z_]+@", v))
            if placeholders:
                f.add("regression", "binaries.info-plist-placeholder",
                      f"the embedded Info.plist still has unexpanded placeholders in {', '.join(placeholders)}")


def normalize_alias_help(text):
    return re.sub(r"(?m)^Usage: rift-cli\b", "Usage: rift", text)


def _alias_rules(rift, cli, f):
    """rift-cli is the deprecated spelling of the same tree. Everything it
    accepts, rift has to accept, with the same help -- else the docs that say
    `rift` everywhere are wrong for someone."""
    only_cli = sorted(set(cli) - set(rift))
    if only_cli:
        f.add("regression", "binaries.help-alias",
              f"rift-cli has commands rift lacks: {', '.join(repr(p) for p in only_cli[:10])}")
    differ = sorted(p for p in set(cli) & set(rift) if p and normalize_alias_help(cli[p]) != rift[p])
    if differ:
        diff = []
        for p in differ[:3]:
            diff += [f"--- {p}"] + list(difflib.unified_diff(
                rift[p].splitlines(), normalize_alias_help(cli[p]).splitlines(), "rift", "rift-cli", lineterm="", n=1))[2:12]
        f.add("regression", "binaries.help-alias",
              f"rift and rift-cli print different help for {len(differ)} shared command(s): "
              f"{', '.join(repr(p) for p in differ[:8])}", "\n".join(diff))


def _signing_rules(cur, f, ctx):
    s = cur["signing"]
    identity = s.get("identity")
    if not s.get("justfile_identity"):
        f.add("regression", "signing.justfile-identity", "the justfile names no default signing identity")
    if identity == "-":
        f.add("regression", "signing.identity-adhoc",
              "the signing identity is ad-hoc ('-'): its designated requirement is the cdhash, so every "
              "rebuild loses the Accessibility grant (docs/development.md)")
    if not s.get("bundle_identifier"):
        f.add("regression", "signing.bundle-identifier", "assets/Info.plist has no CFBundleIdentifier")
    source = s.get("embedded_plist_source") or ""
    if s.get("info_plist_placeholders") and "OUT_DIR" not in source:
        f.add("regression", "signing.info-plist-placeholder",
              f"assets/Info.plist carries placeholders ({', '.join(s['info_plist_placeholders'])}) "
              f"but src/bin/rift.rs embeds it unexpanded ({source})")
    install = s.get("justfile_install") or {}
    if install.get("assembles_bundle") and not install.get("swaps_bundle_by_rename"):
        f.add("regression", "signing.just-dev-bundle-swap",
              "`just dev` assembles Rift.app but no longer renames it into place: replacing the executable inside a "
              "signed bundle breaks the seal, and macOS refuses the Accessibility grant")
    if ctx.static or "keychain" not in s:
        return
    if not (s.get("keychain") or {}).get("identity_present"):
        f.add("regression", "signing.keychain",
              f"{identity!r} is not a valid codesigning identity in the keychain: `just dev` cannot sign")
        return
    cert = s.get("certificate") or {}
    if cert.get("not_after"):
        try:
            left = (time.mktime(time.strptime(cert["not_after"], "%Y-%m-%d")) - time.time()) / 86400
        except ValueError:
            left = None
        if left is not None and left < 0:
            f.add("regression", "signing.certificate-expiry", f"the signing certificate expired on {cert['not_after']}")
        elif left is not None and left < CERT_WARN_DAYS:
            f.add("review", "signing.certificate-expiry",
                  f"the signing certificate expires on {cert['not_after']} ({left:.0f} days): renew it and the "
                  "three APPLE_* secrets (docs/ci-setup.md)")
    for key, label in (("just_dev", "the way `just dev` signs"), ("release_shape", "the way release.yml signs")):
        entry = s.get(key)
        if entry is None:
            continue
        if not entry.get("ok"):
            timed_out = "timed out" in (entry.get("error") or "")
            f.add("error" if timed_out else "regression", f"signing.{key}",
                  f"codesign failed signing a copy {label}: {entry.get('error')}")
            continue
        _requirement_rules(entry.get("requirement"), s.get("bundle_identifier"), f, label)
        if not entry.get("verifies"):
            f.add("regression", "signing.verify", f"codesign --verify --strict rejects a copy signed {label}")
    bundle = s.get("release_bundle")
    if bundle is not None:
        if not bundle.get("ok"):
            timed_out = "timed out" in (bundle.get("error") or "")
            f.add("error" if timed_out else "regression", "signing.release_bundle",
                  f"Rift.app could not be assembled and signed the way release.yml does: {bundle.get('error')}")
        else:
            _requirement_rules(bundle.get("requirement"), s.get("bundle_identifier"), f, "as Rift.app")
            if not bundle.get("verifies"):
                f.add("regression", "signing.bundle-verify", "codesign --verify --strict rejects Rift.app signed as release.yml signs it")
            if "runtime" not in (bundle.get("flags") or []):
                f.add("regression", "signing.bundle-hardened", "Rift.app signed with --options runtime has no runtime flag")
            if not bundle.get("launches"):
                f.add("regression", "signing.bundle-launch",
                      f"rift inside Rift.app does not start: {bundle.get('_version_line')!r}")
            bare = (s.get("just_dev") or {}).get("requirement")
            if bare and bundle.get("requirement") != bare:
                f.add("review", "signing.bundle-requirement",
                      "Rift.app's designated requirement differs from a bare rift signed the same way",
                      f"- {bare}\n+ {bundle.get('requirement')}")
    shape = s.get("release_shape") or {}
    if shape.get("ok"):
        if "runtime" not in (shape.get("flags") or []):
            f.add("regression", "signing.hardened", "a copy signed with --options runtime has no runtime flag")
        if not shape.get("launches"):
            f.add("regression", "signing.hardened-launch",
                  f"rift signed with the hardened runtime does not start: {shape.get('_version_line')!r}")
        if (s.get("just_dev") or {}).get("requirement") and shape.get("requirement") != s["just_dev"]["requirement"]:
            f.add("review", "signing.release-shape-requirement",
                  "the hardened-runtime signature has a different designated requirement from `just dev`'s, "
                  "so a grant would not carry between them")


def _requirement_rules(requirement, bundle, f, label):
    if not requirement:
        f.add("regression", "signing.requirement", f"no designated requirement on a copy signed {label}")
        return
    if "cdhash" in requirement:
        f.add("regression", "signing.dr-cdhash",
              f"the designated requirement ({label}) is pinned to a cdhash: Accessibility is lost on every "
              f"rebuild. {requirement}")
    if bundle and f'identifier "{bundle}"' not in requirement:
        f.add("regression", "signing.dr-identifier",
              f"the designated requirement ({label}) does not name {bundle!r}: {requirement}")


def _versioning_rules(cur, f, ctx):
    v = cur["versioning"]
    version = v.get("cargo_version")
    if not version:
        f.add("regression", "versioning.cargo-version", "no [package] version in Cargo.toml")
        return
    if v.get("cargo_version_awk") != version:
        f.add("regression", "versioning.cargo-parsers",
              f"release.yml's two readings of Cargo.toml disagree: sed {version!r}, awk {v.get('cargo_version_awk')!r}")
    if v.get("lock_version") != version:
        f.add("regression", "versioning.lock-agrees",
              f"Cargo.lock says rift-wm {v.get('lock_version')}, Cargo.toml says {version}: `just bump {version}`, "
              "then commit the lockfile")
    if not v.get("semver"):
        f.add("regression", "versioning.semver", f"{version!r} is not semver")
    if not v.get("fork_suffix"):
        f.add("regression", "versioning.fork-suffix", f"{version!r} lacks the fork suffix <upstream>-plus.<n>")
    elif v.get("upstream_base") and v["fork_suffix"]["base"] != v["upstream_base"]:
        f.add("regression", "versioning.upstream-base",
              f"the version says upstream {v['fork_suffix']['base']}, but HEAD contains upstream "
              f"v{v['upstream_base']}: the next release is {v['upstream_base']}-plus.1")
    changelog = v.get("changelog") or {}
    if changelog.get("first_section") != "Unreleased":
        f.add("review", "versioning.changelog-unreleased",
              f"CHANGELOG.md's first section is {changelog.get('first_section')!r}, not [Unreleased]")
    if v.get("state") == "bumped-undocumented":
        f.add("regression", "versioning.changelog-section",
              f"Cargo.toml is at {version}, which is untagged and has no '## [{version}]' in CHANGELOG.md: "
              "`just tag` and release.yml would both refuse it")
    elif not changelog.get("section"):
        f.add("regression", "versioning.changelog-section", f"CHANGELOG.md has no '## [{version}]' section")
    elif not changelog.get("notes"):
        f.add("review", "versioning.release-notes",
              f"the '## [{version}]' section is empty: the release falls back to generated notes")
    tag = v.get("tag") or {}
    if v.get("state") == "tag-elsewhere":
        f.add("regression", "versioning.tag", f"{tag.get('name')} exists but is not an ancestor of HEAD")
    if tag.get("exists") and tag.get("version_at_tag") != version:
        f.add("regression", "versioning.tag",
              f"{tag['name']} points at a Cargo.toml that says {tag.get('version_at_tag')!r}")
    if tag.get("exists") and not tag.get("annotated"):
        f.add("review", "versioning.tag-lightweight",
              f"{tag['name']} is a lightweight tag; `just tag` makes annotated ones and tag.yml lightweight ones")
    failed = [s for s in v.get("release_agreement") or [] if not s["ok"]]
    if failed:
        f.add("regression", "versioning.release-agreement",
              f"release.yml would refuse v{version}: " + "; ".join(f"{s['step']}: {s['message']}" for s in failed))
    table = ((cur.get("workflows") or {}).get("release") or {}).get("decision_table") or {}
    shell = (table.get("signed/secrets") or {}).get("outcome", "")
    shell_refuses = shell.startswith("failed at") and not re.search(r"Codesign|sign", shell.split(":")[0])
    if table and bool(failed) != shell_refuses:
        f.add("review", "versioning.agreement-reimplementation",
              f"release.yml's own steps {'refuse' if shell_refuses else 'accept'} v{version} ({shell}) but the "
              f"local re-implementation {'refuses' if failed else 'accepts'} it: one of them has drifted")
    grammar = v.get("semver_grammar") or {}
    if grammar.get("justfile") and grammar.get("release_yml") and grammar["justfile"] != grammar["release_yml"]:
        f.add("review", "versioning.semver-grammar", "the justfile and release.yml no longer accept the same versions")


REQUIRED_WORKFLOWS = ("release.yml", "tap.yml", "test.yml")


def _workflows_rules(cur, f, ctx):
    w = cur["workflows"]
    for name, facts in sorted(w.get("files", {}).items()):
        if facts.get("parse_error"):
            f.add("error", "workflows.parse", f"could not read .github/workflows/{name}: {facts['parse_error']}")
        if facts.get("duplicate_keys"):
            f.add("regression", "workflows.duplicate-key",
                  f".github/workflows/{name} repeats a key ({', '.join(facts['duplicate_keys'])}); GitHub refuses "
                  "the whole workflow as 'a workflow file issue'")
    for name in REQUIRED_WORKFLOWS:
        if name not in w.get("files", {}):
            f.add("regression", "workflows.required", f".github/workflows/{name} is gone")
    r = w.get("release")
    if not r:
        f.add("regression", "workflows.release-missing", "no release workflow (none signs with codesign)")
        return
    name = r["workflow"]
    if not r.get("mode_from_vars"):
        f.add("regression", "workflows.signing-mode-source",
              f"{name} no longer reads the signature mode from vars.MACOS_SIGNING (docs/ci-setup.md)")
    if r.get("modes_accepted") not in (None, ["adhoc", "notarized", "signed"]):
        f.add("review", "workflows.signing-modes", f"{name} accepts MACOS_SIGNING {r.get('modes_accepted')}")
    if not r.get("hardened_runtime"):
        f.add("regression", "workflows.hardened-runtime", f"{name} signs without --options runtime: "
              + "; ".join(r.get("codesign_lines") or ["no codesign line"]))
    if r.get("identifier_override"):
        f.add("regression", "workflows.identifier-override",
              f"{name} overrides the signing identifier ({', '.join(r['identifier_override'])}): the release's "
              "designated requirement then differs from `just dev`'s, and every user re-grants Accessibility")
    targets = set(r.get("targets") or [])
    if not {"aarch64-apple-darwin", "x86_64-apple-darwin"} <= targets or not r.get("universal"):
        f.add("regression", "workflows.release-targets",
              f"{name} no longer builds a universal aarch64 + x86_64 binary ({sorted(targets)}, lipo: {r.get('universal')})")
    members = r.get("archive_members")
    if members is not None and (not {"rift", "Rift.app"} & set(members)
                                or not {"rift-cli", "rift.default.toml"} <= set(members)):
        f.add("regression", "workflows.archive",
              f"the release archive holds {members}; the formula installs Rift.app (a bare rift before the app), "
              "rift-cli and rift.default.toml")
    if members is not None and "Rift.app" in members and not r.get("bundles_app"):
        f.add("regression", "workflows.archive-bundle",
              f"{name} ships Rift.app but does not assemble it with scripts/bundle-app.sh, which checks the bundle's "
              "Info.plist against the one each slice embeds")
    if not r.get("draft"):
        f.add("review", "workflows.draft", f"{name} no longer opens a draft; tap.yml bumps the formula on publish")
    if not r.get("notes_from_changelog"):
        f.add("review", "workflows.notes", f"{name} no longer takes its release notes from CHANGELOG.md")
    _decision_rules(name, r.get("decision_table") or {}, f)
    assets = w.get("assets") or {}
    tap = set(assets.get("tap.yml") or [])
    if tap and not tap <= set(assets.get(name) or []):
        f.add("regression", "workflows.asset-name",
              f"tap.yml downloads {sorted(tap)} but {name} uploads {assets.get(name)}: the formula bump would 404")


def _decision_rules(name, table, f):
    """The signing contract from docs/ci-setup.md, checked against what the
    workflow actually does in each mode: the variable picks the signature,
    and whether Apple secrets happen to be set never changes the path."""
    problems = []

    def get(key):
        return table.get(key) or {}

    for key, entry in sorted(table.items()):
        if entry.get("condition_secret_reads"):
            problems.append(f"{key}: a step's if: reads secrets ({'; '.join(entry['condition_secret_reads'])})")
        if any(op["target"] and re.search(r"payload|loader|osax", op["target"]) for op in entry.get("signed", [])):
            problems.append(f"{key}: signs the scripting addition ({entry['signed']})")
        for op in entry.get("signed", []):
            if not op.get("runtime"):
                problems.append(f"{key}: signs {op['target']} without the hardened runtime")
    blind = sorted(set(step for entry in table.values() for step in entry.get("not_emulated", [])))
    if blind:
        f.add("error", "workflows.signing-emulation",
              f"{name}: could not emulate {'; '.join(blind)}: the signature each MACOS_SIGNING mode produces "
              "is unknown, so the signing contract below is judged without it")
    for mode in ("unset", "adhoc"):
        with_, without = get(f"{mode}/secrets"), get(f"{mode}/no-secrets")
        for label, e in (("secrets", with_), ("no-secrets", without)):
            if e.get("outcome") != "ok":
                problems.append(f"{mode}/{label}: {e.get('outcome')}")
            if not e.get("signed") and not blind:
                problems.append(f"{mode}/{label}: nothing was signed")
            if any(op["identity"] != "adhoc" for op in e.get("signed", [])):
                problems.append(f"{mode}/{label}: signs with {sorted(set(op['identity'] for op in e['signed']))}, not ad-hoc")
            stray = [s for s in e.get("secrets_read", []) if s not in ("HOMEBREW_TAP_TOKEN",)]
            if stray:
                problems.append(f"{mode}/{label}: reads {', '.join(stray)} although nothing is to be signed with them")
        if with_.get("ran") != without.get("ran"):
            problems.append(f"{mode}: the steps that run depend on whether secrets are set")
    for mode in ("signed", "notarized"):
        with_, without = get(f"{mode}/secrets"), get(f"{mode}/no-secrets")
        if with_.get("outcome") != "ok":
            problems.append(f"{mode}/secrets: {with_.get('outcome')}")
        ops = with_.get("signed", [])
        if (not ops and not blind) or any(not op["identity"].startswith("secret:") for op in ops):
            problems.append(f"{mode}/secrets: signs with {sorted(set(op['identity'] for op in ops)) or 'nothing'}")
        if any(op.get("timestamp") != "secure" for op in ops):
            problems.append(f"{mode}/secrets: signs without a secure timestamp")
        if with_.get("notarized") != (mode == "notarized"):
            problems.append(f"{mode}/secrets: notarizes={with_.get('notarized')}")
        if without.get("outcome") == "ok" or any(op["identity"] == "adhoc" for op in without.get("signed", [])):
            problems.append(f"{mode}/no-secrets: falls back to {without.get('signed') or 'success'} instead of failing")
        ran_with, ran_without = with_.get("ran") or [], without.get("ran") or []
        if ran_without != ran_with[:len(ran_without)]:
            problems.append(f"{mode}: the steps that run before the failure depend on whether secrets are set")
    for label in ("bogus/secrets", "bogus/no-secrets"):
        e = get(label)
        if e.get("outcome") == "ok" or e.get("signed"):
            problems.append(f"{label}: an unknown MACOS_SIGNING value did not stop the run before signing")
    if not table:
        problems.append("no decision table")
    for p in problems:
        f.add("regression", "workflows.signing-decision", f"{name}: {p}")


def _hygiene_rules(cur, f, ctx):
    h = cur["hygiene"]
    for where, invocations in sorted((h.get("fmt_invocations") or {}).items()):
        for inv in invocations:
            why = None
            if inv.startswith("cargo"):
                why = "cargo fmt formats the whole crate"
            elif "--all" in inv.split():
                why = "--all reformats the tree inherited from upstream"
            elif inv.startswith("rustfmt") and "--skip-children" not in inv:
                why = "without --skip-children rustfmt follows `mod` into every child module"
            if why:
                f.add("regression", "hygiene.fmt", f"{where}: `{inv}`: {why} (AGENTS.md: only changed files)")
    for where, flags in sorted((h.get("upstream_subtraction") or {}).items()):
        lost = [k for k, ok in sorted(flags.items()) if not ok]
        if lost:
            f.add("regression", "hygiene.fmt-subtraction",
                  f"{where} lost {', '.join('--no-merges' if k == 'no_merges' else '--not --remotes=upstream' for k in lost)}: "
                  "the format gate would hand nightly rustfmt every file upstream touched")
    lic = h.get("license_yabai") or {}
    if not lic.get("present") or not lic.get("mit"):
        f.add("regression", "hygiene.license", "src/osax/LICENSE-yabai is missing or no longer the MIT notice")
    readme = h.get("readme") or {}
    if readme.get("bytes", 0) > README_MAX_BYTES:
        f.add("regression", "hygiene.readme-size",
              f"README.md is {readme['bytes']} bytes, past the {README_MAX_BYTES} it is held to; move prose to docs/")
    if not readme.get("install_line"):
        f.add("regression", "hygiene.readme-install", "README.md no longer says `brew install performave/tap/rift-plus`")


RULES = {"toolchain": _toolchain_rules, "build": _build_rules, "osax": _osax_rules, "binaries": _binaries_rules,
         "signing": _signing_rules, "versioning": _versioning_rules, "workflows": _workflows_rules,
         "hygiene": _hygiene_rules}


def apply_rules(cur, f, ctx):
    for section in SECTIONS:
        if section in cur and section in RULES:
            RULES[section](cur, f, ctx)


# ---------------------------------------------------------------- comparing against a baseline

MISSING = object()


def leaf_diff(a, b, path=()):
    """(path, old, new) for every leaf that differs. Keys starting with `_`
    are context: recorded and printed, never compared."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            if str(key).startswith("_"):
                continue
            yield from leaf_diff(a.get(key, MISSING), b.get(key, MISSING), path + (key,))
        return
    if a is MISSING:
        a = None
    if b is MISSING:
        b = None
    if a != b:
        yield path, a, b


def describe_change(old, new):
    if isinstance(old, list) and isinstance(new, list) and \
            all(not isinstance(x, (dict, list)) for x in old + new):
        added = [x for x in new if x not in old]
        removed = [x for x in old if x not in new]
        parts = ([f"added {', '.join(map(str, added))}"] if added else []) + \
                ([f"removed {', '.join(map(str, removed))}"] if removed else [])
        return "; ".join(parts) or "reordered"
    return f"{fmt_value(old)} -> {fmt_value(new)}"


def _dotted(path):
    return ".".join(str(p) for p in path)


def _short_dylib(name):
    m = re.search(r"/([^/]+)\.framework/", name)
    return m.group(1) if m else os.path.basename(name.split(" ")[0])


def _compare_toolchain(b, c, f):
    for path, old, new in leaf_diff(b, c):
        f.add("info", f"toolchain.{_dotted(path)}", f"toolchain {_dotted(path)}: {describe_change(old, new)}")
    return {()}


def _compare_build(b, c, f):
    if (b.get("rustc"), b.get("toolchain")) != (c.get("rustc"), c.get("toolchain")):
        f.add("info", "build.toolchain", f"built with rustc {b.get('rustc')} [{b.get('toolchain')}] for the "
              f"baseline, rustc {c.get('rustc')} [{c.get('toolchain')}] now")
    labels = {"check": "cargo check", "release_fast": "release-fast build", "x86_64": "x86_64 check"}
    for key, label in labels.items():
        old, new = b.get(key) or {}, c.get(key) or {}
        if "skipped" in old or "skipped" in new:
            continue
        if key == "check" and b.get("rustc") != c.get("rustc"):
            # New lints come with new compilers. Where the baseline also ran
            # `cargo check` on this run's compiler, its warnings are the ones
            # to compare with, so a toolchain's lints are not read as the merge's.
            same = [e for e in (b.get("also") or {}).values()
                    if e.get("rustc") == c.get("rustc") and e.get("warning_list") is not None]
            if same:
                old = same[0]
                label = f"cargo check (against the baseline's own rustc {c.get('rustc')} check)"
            else:
                label = f"cargo check (baseline built with rustc {b.get('rustc')}, this with {c.get('rustc')})"
        added_kinds = sorted(set(new.get("warning_kinds") or {}) - set(old.get("warning_kinds") or {}))
        added = [w for w in new.get("warning_list") or [] if w not in (old.get("warning_list") or [])]
        if added or added_kinds or new.get("warnings_unique", 0) > old.get("warnings_unique", 0):
            f.add("review", f"build.{key}.warnings",
                  f"{label}: {old.get('warnings_unique', 0)} -> {new.get('warnings_unique', 0)} warning(s)"
                  + (f"; new kinds {', '.join(added_kinds)}" if added_kinds else ""), "\n".join(added[:40]))
        elif new.get("warnings_unique", 0) < old.get("warnings_unique", 0):
            f.add("info", f"build.{key}.warnings",
                  f"{label}: {old.get('warnings_unique')} -> {new.get('warnings_unique')} warning(s)")
        added_cargo = [w for w in new.get("cargo_warnings") or [] if w not in (old.get("cargo_warnings") or [])]
        if added_cargo:
            f.add("review", f"build.{key}.cargo-warnings", f"{label}: cargo now warns", "\n".join(added_cargo))
    for tc in sorted(set(b.get("also") or {}) | set(c.get("also") or {})):
        old, new = (b.get("also") or {}).get(tc), (c.get("also") or {}).get(tc)
        if old and new and old.get("ok") != new.get("ok"):
            f.add("review", "build.also", f"compiles on rustc {tc}: {'yes' if old.get('ok') else 'no'} in the "
                  f"baseline, {'yes' if new.get('ok') else 'no'} now", "\n".join(new.get("errors") or []))
        elif new and not old:
            f.add("info", "build.also", f"rustc {tc}: {'compiles' if new.get('ok') else 'does not compile'} "
                  "(not checked in the baseline)")
    return {("check",), ("release_fast",), ("x86_64",), ("also",), ("toolchain",), ("rustc",), ("osax_unit_test",)}


def _compare_osax(b, c, f):
    for key in ("version_header", "version_rust"):
        if b.get(key) != c.get(key):
            f.add("info", f"osax.{key}", f"OSAX_VERSION ({'common.h' if key == 'version_header' else 'osax.rs'}): "
                  f"{b.get(key)} -> {c.get(key)}")
    handled = {("version_header",), ("version_rust",), ("build_rs_bakes_manifest_dir",)}
    if c.get("build_rs_bakes_manifest_dir"):
        f.add("standing" if b.get("build_rs_bakes_manifest_dir") else "regression", "osax.manifest-dir",
              BAKED_MANIFEST_DIR)
    elif b.get("build_rs_bakes_manifest_dir"):
        f.add("info", "osax.manifest-dir", "build.rs no longer bakes CARGO_MANIFEST_DIR in at compile time")
    for name in sorted(set(b.get("artefacts") or {}) & set(c.get("artefacts") or {})):
        old, new = b["artefacts"][name], c["artefacts"][name]
        if old.get("size_kib") and new.get("size_kib"):
            ratio = new["size_kib"] / old["size_kib"]
            if abs(ratio - 1) > OSAX_SIZE_TOLERANCE:
                f.add("review", "osax.artefact-size",
                      f"{name}: {old['size_kib']} KiB -> {new['size_kib']} KiB ({(ratio - 1) * 100:+.0f}%)")
        handled.add(("artefacts", name, "size_kib"))
    return handled


def _compare_binaries(b, c, f):
    handled = set()
    for name in ("rift", "rift-cli"):
        old, new = b.get(name) or {}, c.get(name) or {}
        handled |= {(name, "version_line"), (name, "size_kib"), (name, "dylibs")}
        if old.get("version_line") != new.get("version_line"):
            f.add("info", f"binaries.{name}.version", f"{name} --version: {old.get('version_line')!r} -> "
                  f"{new.get('version_line')!r}")
        if old.get("size_kib") and new.get("size_kib"):
            ratio = new["size_kib"] / old["size_kib"]
            if abs(ratio - 1) > SIZE_TOLERANCE:
                f.add("review", "binaries.size", f"{name}: {old['size_kib']} KiB -> {new['size_kib']} KiB "
                      f"({(ratio - 1) * 100:+.0f}%, tolerance {SIZE_TOLERANCE:.0%})")
        gone = [d for d in old.get("dylibs") or [] if d not in (new.get("dylibs") or [])]
        came = [d for d in new.get("dylibs") or [] if d not in (old.get("dylibs") or [])]
        if gone or came:
            f.add("review", "binaries.dylibs", f"{name}: " + "; ".join(
                ([f"now links {', '.join(_short_dylib(d) for d in came)}"] if came else []) +
                ([f"no longer links {', '.join(_short_dylib(d) for d in gone)}"] if gone else [])),
                "\n".join([f"+ {d}" for d in came] + [f"- {d}" for d in gone]))
    old_help, new_help = b.get("help") or {}, c.get("help") or {}
    handled.add(("help",))
    for name in sorted(set(old_help) | set(new_help)):
        before, after = old_help.get(name) or {}, new_help.get(name) or {}
        removed = sorted(set(before) - set(after))
        added = sorted(set(after) - set(before))
        if removed:
            f.add("regression", "binaries.help-removed",
                  f"{name} no longer has {len(removed)} command(s) scripts and hotkeys may call: "
                  + ", ".join(repr(p) for p in removed[:12]) + (" ..." if len(removed) > 12 else ""))
        if added:
            f.add("review", "binaries.help-added", f"{name} has {len(added)} new command(s): "
                  + ", ".join(repr(p) for p in added[:12]) + (" ..." if len(added) > 12 else ""))
        if name == "rift-cli":
            continue  # its shared help is held equal to rift's by the alias rule
        changed = sorted(p for p in set(before) & set(after) if before[p] != after[p])
        if changed:
            detail = []
            for p in changed[:15]:
                diff = list(difflib.unified_diff(before[p].splitlines(), after[p].splitlines(), lineterm="", n=0))[2:]
                diff = [l for l in diff if not l.startswith("@@")]
                detail += [f"--- {p or '(root)'}"] + diff[:12] + (["  ..."] if len(diff) > 12 else [])
            if len(changed) > 15:
                detail.append(f"... and {len(changed) - 15} more")
            f.add("review", "binaries.help-changed", f"{name}: help text changed for {len(changed)} command(s)",
                  "\n".join(detail))
    return handled


def _compare_signing(b, c, f):
    handled = {("just_dev",), ("bundle_identifier",), ("certificate",), ("keychain", "identity_sha1")}
    if b.get("bundle_identifier") != c.get("bundle_identifier"):
        f.add("regression", "signing.bundle-identifier-changed",
              f"assets/Info.plist CFBundleIdentifier {b.get('bundle_identifier')!r} -> {c.get('bundle_identifier')!r}: "
              "the designated requirement follows it, so every installed rift loses its Accessibility grant on upgrade")
    old, new = b.get("just_dev") or {}, c.get("just_dev") or {}
    if old.get("requirement") and new.get("requirement") and old["requirement"] != new["requirement"]:
        deliberate = b.get("identity") != c.get("identity")
        f.add("review" if deliberate else "regression", "signing.dr-changed",
              "the designated requirement changed" + (" with the signing identity" if deliberate else "")
              + ": TCC grants recorded against the old one no longer match",
              f"- {old['requirement']}\n+ {new['requirement']}")
    for key in ("identifier", "team", "flags", "authority", "verifies", "ok"):
        if old.get(key) != new.get(key) and not (key == "identifier" and old.get("requirement") != new.get("requirement")):
            f.add("review", f"signing.just_dev.{key}", f"`just dev` signature {key}: {describe_change(old.get(key), new.get(key))}")
    oc, nc = b.get("certificate") or {}, c.get("certificate") or {}
    if oc.get("not_after") != nc.get("not_after"):
        f.add("info", "signing.certificate", f"signing certificate valid until {oc.get('not_after')} -> {nc.get('not_after')}")
    return handled


def _compare_versioning(b, c, f):
    if b.get("cargo_version") != c.get("cargo_version"):
        f.add("info", "versioning.version", f"version {b.get('cargo_version')} -> {c.get('cargo_version')} "
              f"({b.get('state')} -> {c.get('state')})")
    elif b.get("state") != c.get("state"):
        f.add("info", "versioning.state", f"{c.get('cargo_version')}: {b.get('state')} -> {c.get('state')}")
    if b.get("upstream_base") != c.get("upstream_base"):
        f.add("info", "versioning.upstream", f"newest upstream release in HEAD: v{b.get('upstream_base')} -> v{c.get('upstream_base')}")
    oc, nc = b.get("changelog") or {}, c.get("changelog") or {}
    new_sections = [s for s in nc.get("subsections") or [] if s not in (oc.get("subsections") or [])]
    if new_sections:
        f.add("review", "versioning.changelog-subsections",
              f"CHANGELOG.md has new kinds of section: {', '.join(new_sections)} (Keep a Changelog: Added, Changed, "
              "Deprecated, Removed, Fixed, Security; this fork adds 'Declined from upstream')")
    if b.get("cargo_version") == c.get("cargo_version") and c.get("state") == "released" and \
            (oc.get("notes") or {}).get("sha256") != (nc.get("notes") or {}).get("sha256"):
        f.add("review", "versioning.release-notes-edited",
              f"the CHANGELOG section of the released {c.get('cargo_version')} changed after its release")
    strip = ((c.get("profiles") or {}).get("release") or {}).get("strip")
    if release_strips(c):
        f.add("standing" if release_strips(b) else "regression", "versioning.release-stripped",
              STRIPPED_RELEASE.format(strip=strip))
    elif release_strips(b):
        f.add("info", "versioning.release-stripped", "the release profile no longer strips")
    return {("cargo_version",), ("cargo_version_awk",), ("lock_version",), ("fork_suffix",), ("upstream_base",),
            ("tag",), ("state",), ("changelog",), ("release_agreement",), ("semver",), ("profiles", "release", "strip")}


def _workflow_summary(facts):
    parts = [f"on {', '.join(sorted(facts.get('triggers') or {})) or 'nothing'}"]
    if facts.get("repositories"):
        parts.append("repositories " + ", ".join(facts["repositories"]))
    if facts.get("secrets"):
        parts.append("secrets " + ", ".join(facts["secrets"]))
    if facts.get("pushes", {}).get("tags"):
        parts.append("pushes tags")
    parts.append("runs on " + ", ".join(sorted(set((facts.get("runs_on") or {}).values()))))
    return "; ".join(parts)


def _compare_workflows(b, c, f):
    old_files, new_files = b.get("files") or {}, c.get("files") or {}
    for name in sorted(set(new_files) - set(old_files)):
        f.add("review", "workflows.new-workflow",
              f".github/workflows/{name} is new -- decide on it before pushing (docs/upstream-sync.md, "
              f"'The workflows come too'): {_workflow_summary(new_files[name])}")
    for name in sorted(set(old_files) - set(new_files)):
        f.add("regression" if name in REQUIRED_WORKFLOWS else "review", "workflows.removed-workflow",
              f".github/workflows/{name} is gone ({_workflow_summary(old_files[name])})")
    for name in sorted(set(old_files) & set(new_files)):
        changes = [(p, o, n) for p, o, n in leaf_diff(old_files[name], new_files[name]) if p != ("sha256",)]
        if changes:
            f.add("review", "workflows.changed", f".github/workflows/{name}: "
                  + ", ".join(sorted(set(_dotted(p[:1]) for p, _, _ in changes))),
                  "\n".join(f"{_dotted(p)}: {describe_change(o, n)}" for p, o, n in changes[:30]))
        elif old_files[name].get("sha256") != new_files[name].get("sha256"):
            f.add("info", "workflows.edited", f".github/workflows/{name} changed in ways this harness reads as equivalent")
    key = lambda h: (h["file"], h["kind"], h["detail"])
    old_h = {key(h) for h in b.get("hazards") or []}
    for h in c.get("hazards") or []:
        if key(h) in old_h:
            f.add("standing", "workflows.hazard", f"{h['file']}: {h['kind']}: {h['detail']}")
        else:
            f.add("regression", "workflows.hazard", f"{h['file']}: {h['kind']}: {h['detail']}")
    for h in sorted(old_h - {key(h) for h in c.get("hazards") or []}):
        f.add("info", "workflows.hazard-gone", f"{h[0]}: {h[1]} is gone")
    ob, nb = b.get("release") or {}, c.get("release") or {}
    old_t, new_t = ob.get("decision_table") or {}, nb.get("decision_table") or {}
    for scenario in sorted(set(old_t) | set(new_t)):
        o, n = old_t.get(scenario) or {}, new_t.get(scenario) or {}
        diffs = [f"{_dotted(p)}: {describe_change(x, y)}" for p, x, y in leaf_diff(o, n)]
        if diffs:
            f.add("review", "workflows.signing-changed", f"release signing, MACOS_SIGNING={scenario}: "
                  f"{'; '.join(d.split(':')[0] for d in diffs)}", "\n".join(diffs))
    old_s, new_s = ob.get("signing_steps") or {}, nb.get("signing_steps") or {}
    for step in sorted(set(old_s) | set(new_s)):
        o, n = old_s.get(step), new_s.get(step)
        if (o or {}).get("sha256") != (n or {}).get("sha256"):
            text_o = json.dumps({k: v for k, v in (o or {}).items() if k != "sha256"}, indent=1, sort_keys=True)
            text_n = json.dumps({k: v for k, v in (n or {}).items() if k != "sha256"}, indent=1, sort_keys=True)
            diff = list(difflib.unified_diff(text_o.splitlines(), text_n.splitlines(), lineterm="", n=1))[2:]
            f.add("review", "workflows.signing-step",
                  f"release signing step {step!r} {'is new' if not o else 'is gone' if not n else 'changed'}",
                  "\n".join(diff[:40]))
    return {("files",), ("hazards",), ("release", "decision_table"), ("release", "signing_steps")}


def _compare_hygiene(b, c, f):
    old, new = set(b.get("broken_links") or []), set(c.get("broken_links") or [])
    for link in sorted(new - old):
        f.add("regression", "hygiene.broken-links", f"broken link: {link}")
    for link in sorted(new & old):
        f.add("standing", "hygiene.broken-links", f"broken link: {link}")
    for link in sorted(old - new):
        f.add("info", "hygiene.broken-links", f"fixed: {link}")
    orphans = sorted(set(c.get("orphan_docs") or []) - set(b.get("orphan_docs") or []))
    if orphans:
        f.add("review", "hygiene.orphan-docs", f"nothing links to {', '.join(orphans)}")
    ob, nb = (b.get("readme") or {}).get("bytes"), (c.get("readme") or {}).get("bytes")
    if ob and nb and nb > ob * 1.25:
        f.add("review", "hygiene.readme-growth", f"README.md grew from {ob} to {nb} bytes")
    return {("broken_links",), ("orphan_docs",), ("readme", "bytes"), ("readme", "lines")}


COMPARE = {"toolchain": _compare_toolchain, "build": _compare_build, "osax": _compare_osax,
           "binaries": _compare_binaries, "signing": _compare_signing, "versioning": _compare_versioning,
           "workflows": _compare_workflows, "hygiene": _compare_hygiene}


def compare(base, cur, f):
    for section in SECTIONS:
        if section not in cur:
            continue
        if section not in base:
            f.add("info", f"{section}.not-in-baseline", f"the baseline has no {section} section")
            continue
        old_facts = base[section]
        if section in ("osax", "signing"):
            # Static runs leave out what needs a build or the keychain.
            old_facts = {k: v for k, v in old_facts.items() if k in cur[section]}
        handled = COMPARE[section](old_facts, cur[section], f) or set()
        for path, old, new in leaf_diff(old_facts, cur[section]):
            if any(path[:len(h)] == h for h in handled):
                continue
            f.add("review", f"{section}.{_dotted(path)}", f"{section} {_dotted(path)}: {describe_change(old, new)}")


BAKED_MANIFEST_DIR = ('build.rs finds src/osax with env!("CARGO_MANIFEST_DIR"), fixed when the build script '
                      "is compiled: a copy of the tree built into a shared target directory leaves a build "
                      "script that points this checkout's build at the copy (std::env::var is the fix)")


def standing_without_baseline(cur, f):
    """At --baseline time there is nothing to compare with; what would be a
    standing item from now on is listed so whoever records it sees it."""
    for h in (cur.get("workflows") or {}).get("hazards") or []:
        f.add("standing", "workflows.hazard", f"{h['file']}: {h['kind']}: {h['detail']} (recorded as accepted)")
    for link in (cur.get("hygiene") or {}).get("broken_links") or []:
        f.add("standing", "hygiene.broken-links", f"broken link: {link} (recorded as accepted)")
    if (cur.get("osax") or {}).get("build_rs_bakes_manifest_dir"):
        f.add("standing", "osax.manifest-dir", BAKED_MANIFEST_DIR + " (recorded as accepted)")
    if release_strips(cur.get("versioning") or {}):
        strip = cur["versioning"]["profiles"]["release"].get("strip")
        f.add("standing", "versioning.release-stripped", STRIPPED_RELEASE.format(strip=strip) + " (recorded as accepted)")


# ---------------------------------------------------------------- running

COLLECT_STATIC = {"osax": collect_osax, "signing": collect_signing, "versioning": collect_versioning,
                  "workflows": collect_workflows, "hygiene": collect_hygiene}


def collect_all(ctx, sections):
    cur = {}
    if "toolchain" in sections or "build" in sections:
        ctx.say("toolchain")
        cur["toolchain"] = collect_toolchain(ctx)
    if not ctx.static and "build" in sections:
        ctx.say("build")
        cur["build"] = collect_build(ctx, cur["toolchain"])
    # versioning before binaries: the version rules want Cargo.toml and git.
    for section in ("versioning", "osax", "workflows", "hygiene"):
        if section in sections:
            ctx.say(section)
            cur[section] = COLLECT_STATIC[section](ctx)
    if not ctx.static and "binaries" in sections:
        ctx.say("binaries")
        cur["binaries"] = collect_binaries(ctx)
    if "signing" in sections:
        ctx.say("signing")
        cur["signing"] = collect_signing(ctx)
    if "toolchain" not in sections:
        cur.pop("toolchain", None)
    return {s: cur[s] for s in SECTIONS if s in cur}


def meta_for(ctx, cur):
    _, commit, _ = git(ctx, "rev-parse", "HEAD")
    _, when, _ = git(ctx, "show", "-s", "--format=%cI", "HEAD")
    return {"format": FORMAT, "describe": (cur.get("versioning") or {}).get("_describe") or describe(ctx),
            "commit": commit.strip(), "commit_time": when.strip(),
            "rift_version": ((cur.get("binaries") or {}).get("rift") or {}).get("version_line"),
            "toolchain": toolchain_line(cur.get("toolchain")), "static": ctx.static,
            "worktree": getattr(ctx, "worktree", False)}


def describe(ctx):
    _, out, _ = git(ctx, "describe", "--tags", "--always", "--dirty")
    return out.strip()


def write_baseline(folder, cur, meta):
    os.makedirs(folder, exist_ok=True)
    for section, facts in cur.items():
        dump_json(os.path.join(folder, f"{section}.json"), facts)
    present = sorted(n[:-5] for n in os.listdir(folder) if n.endswith(".json") and n != "meta.json")
    meta = dict(meta, sections=present)
    dump_json(os.path.join(folder, "meta.json"), meta)


def load_baseline(folder):
    data = {}
    for section in SECTIONS:
        path = os.path.join(folder, f"{section}.json")
        if os.path.exists(path):
            data[section] = load_json(path)
    meta_path = os.path.join(folder, "meta.json")
    return data, (load_json(meta_path) if os.path.exists(meta_path) else {})


def newest_baseline():
    if not os.path.isdir(BASELINE_DIR):
        return None
    found = []
    for name in os.listdir(BASELINE_DIR):
        meta = os.path.join(BASELINE_DIR, name, "meta.json")
        if os.path.exists(meta):
            found.append((load_json(meta).get("commit_time") or "", name))
    return os.path.join(BASELINE_DIR, max(found)[1]) if found else None


def header(ctx, cur, base_meta=None, base_folder=None):
    v = cur.get("versioning") or {}
    rift = ((cur.get("binaries") or {}).get("rift") or {}).get("version_line")
    state = v.get("_version_state") or {}
    built = rift or f"rift (not built; build.rs would stamp {state.get('expected')})"
    where = "a clean worktree of HEAD" if getattr(ctx, "worktree", False) else "the checkout as it is"
    print(f"  measured:   {built}  [{v.get('_describe')}, {where}]")
    if INJECTED_SDKROOT:
        print(f"  note:       ignoring SDKROOT={INJECTED_SDKROOT}, which xcrun's python3 shim exported; "
              "run with another python3 to build against a chosen SDKROOT")
    if state.get("dirty") and not getattr(ctx, "worktree", False):
        print(f"  note:       tracked files are modified ({', '.join(state.get('dirty_files', [])[:4])}"
              f"{' ...' if len(state.get('dirty_files', [])) > 4 else ''}): the build includes them and the "
              "version says .dirty. --worktree measures HEAD alone.")
    if cur.get("toolchain"):
        print(f"  toolchain:  {toolchain_line(cur['toolchain'])}")
    if base_meta is not None:
        print(f"  baseline:   {os.path.relpath(base_folder, HERE)}: {base_meta.get('rift_version') or '(static)'}")
        print(f"              {base_meta.get('toolchain')}")
        if base_meta.get("format") != FORMAT:
            print(f"  note:       the baseline was recorded by harness format {base_meta.get('format')}, this is "
                  f"{FORMAT}; differences in shape are the harness's")


# One per checkout. A sync has several worktrees of this repository running
# the harness at once, and with one shared path each run's first step removed
# whatever worktree another run was still measuring.
WORKTREE = os.path.join(tempfile.gettempdir(), f"rift-build-release-worktree-{sha256(REPO)[:8]}")


def add_worktree():
    # Always at the same path for a checkout, so cargo's fingerprints for the
    # workspace crates stay comparable from one run to the next.
    run(["git", "-C", REPO, "worktree", "remove", "--force", WORKTREE], env=git_env())
    shutil.rmtree(WORKTREE, ignore_errors=True)
    rc, out, err = run(["git", "-C", REPO, "worktree", "add", "--force", "--detach", WORKTREE, "HEAD"],
                       env=git_env(), timeout=300)
    if rc != 0:
        raise SystemExit(f"build-release: could not add a worktree at {WORKTREE}: {err.strip()}")
    return WORKTREE


def remove_worktree():
    run(["git", "-C", REPO, "worktree", "remove", "--force", WORKTREE], env=git_env())


def make_ctx(args, static):
    ctx = Ctx(static=static, toolchain=args.toolchain, also_toolchains=args.also_check_toolchain or [])
    ctx.worktree = bool(args.worktree)
    if args.worktree:
        ctx.say(f"checking out a detached worktree of HEAD at {WORKTREE}")
        ctx.root = ctx.git_root = os.path.realpath(add_worktree())
        ctx.target_dir = alt_target_dir("worktree" + (f"-{args.toolchain}" if args.toolchain else ""))
    elif args.toolchain:
        default = rustc_facts(None, REPO).get("commit")
        if rustc_facts(args.toolchain, REPO).get("commit") != default:
            ctx.target_dir = alt_target_dir(args.toolchain)
    if ctx.target_dir:
        ctx.say(f"cargo target directory: {scrub(ctx.target_dir)}")
    return ctx


def selected_sections(args):
    wanted = [s.strip() for s in args.sections.split(",")] if args.sections else list(SECTIONS)
    unknown = [s for s in wanted if s not in SECTIONS]
    if unknown:
        raise SystemExit(f"build-release: unknown section(s) {', '.join(unknown)}; choose from {', '.join(SECTIONS)}")
    if args.static:
        wanted = [s for s in wanted if s in STATIC_SECTIONS]
    return wanted


def announce(ctx, mode, sections):
    """The version this run is about to measure, before anything else."""
    version = cargo_version_sed(read(ctx.path("Cargo.toml")) or "")
    state = git_version_state(ctx, version) if version else {}
    print(f"build-release {mode}: rift {state.get('expected') or '(no version)'} "
          f"[{describe(ctx)}] -- {', '.join(sections)}", flush=True)


def cmd_baseline(args):
    ctx = make_ctx(args, args.static)
    try:
        sections = selected_sections(args)
        announce(ctx, "--baseline", sections)
        cur = collect_all(ctx, sections)
        f = Findings()
        apply_rules(cur, f, ctx)
        standing_without_baseline(cur, f)
        name = (cur.get("versioning") or {}).get("_describe") or describe(ctx)
        if not name or "/" in name:
            print(f"build-release: cannot name a baseline from git describe ({name!r})", file=sys.stderr)
            return 2
        folder = os.path.join(BASELINE_DIR, name)
        print()
        header(ctx, cur)
        print()
        f.print()
        blocking = f.of("regression") + f.of("error")
        if blocking and not args.force:
            print(f"\nbuild-release: not recording: {len(blocking)} regression(s) or unmeasured guard(s). "
                  "Fix them, or pass --force to record this state as the baseline anyway.")
            return 1
        write_baseline(folder, cur, meta_for(ctx, cur))
        print(f"\nrecorded {os.path.relpath(folder, REPO)}/ ({', '.join(sorted(cur))})")
        return 0
    finally:
        ctx.cleanup()
        if args.worktree:
            remove_worktree()


def cmd_check(args):
    folder = os.path.join(BASELINE_DIR, args.against) if args.against else newest_baseline()
    if not folder or not os.path.isdir(folder):
        print("build-release: no baseline to compare against; record one with --baseline", file=sys.stderr)
        return 2
    base, base_meta = load_baseline(folder)
    ctx = make_ctx(args, args.static)
    try:
        sections = selected_sections(args)
        announce(ctx, "--check", sections)
        cur = collect_all(ctx, sections)
        arch_then = (base.get("toolchain") or {}).get("host_arch")
        arch_now = (cur.get("toolchain") or {}).get("host_arch")
        if arch_then and arch_now and arch_then != arch_now:
            print(f"build-release: the baseline was recorded on {base['toolchain']['host_arch']}, this is "
                  f"{cur['toolchain']['host_arch']}; sizes, architectures and signatures are not comparable")
            return 2
        f = Findings()
        apply_rules(cur, f, ctx)
        compare(base, cur, f)
        print()
        header(ctx, cur, base_meta, folder)
        print()
        f.print()
        if args.out:
            write_baseline(args.out, cur, meta_for(ctx, cur))
            print(f"\nthis run's recording: {args.out}")
        code = f.exit_code()
        print(f"\nbuild-release: {f.summary()} -> exit {code}")
        return code
    finally:
        ctx.cleanup()
        if args.worktree:
            remove_worktree()


# ---------------------------------------------------------------- selftest
#
# A harness that has never failed has not been shown to test anything. Each
# case below mutates a copy of the tree (or of a recorded baseline, or of a
# built binary) the way a merge plausibly could, and the run has to report
# it with the expected id and severity. An unmodified copy has to come out
# clean, so that a pass means the mutation was seen and not the noise.

class SelftestError(Exception):
    pass


def copy_tracked_tree(dest):
    rc, out, _ = run(["git", "-C", REPO, "ls-files", "-z"], env=git_env())
    for rel in out.split("\0"):
        src = os.path.join(REPO, rel)
        if not rel or not os.path.isfile(src):
            continue
        dst = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.getsize(src) > 512 * 1024:
            open(dst, "wb").close()  # the link check only asks that it exists
        else:
            shutil.copy2(src, dst)


def _edit(root, rel, old, new):
    path = os.path.join(root, rel)
    text = read(path)
    if text is None or old not in text:
        raise SelftestError(f"{rel}: {old!r} not found")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace(old, new, 1))


def _sub(root, rel, pattern, repl, flags=0):
    path = os.path.join(root, rel)
    text, n = re.subn(pattern, repl, read(path) or "", count=1, flags=flags)
    if not n:
        raise SelftestError(f"{rel}: /{pattern}/ matched nothing")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _cargo_version_of(root):
    return cargo_version_sed(read(os.path.join(root, "Cargo.toml")) or "")


DOCS_YML = """name: Update latest documentation

on:
  push:
    branches: [main]
    paths:
      - 'Cargo.toml'

permissions:
  contents: read

jobs:
  dispatch:
    runs-on: ubuntu-latest
    steps:
      - name: Trigger latest documentation build
        uses: peter-evans/repository-dispatch@v3
        with:
          token: ${{ secrets.HOMEBREW_TAP_TOKEN }}
          repository: acsandmann/rift-docs
          event-type: rift-main-updated
"""


def _bump_both(root, version):
    _sub(root, "Cargo.toml", r'(?m)^version = "[^"]*"', f'version = "{version}"')
    _sub(root, "Cargo.lock", r'(name = "rift-wm"\nversion = ")[^"]*"', rf'\g<1>{version}"')


STATIC_CASES = [
    ("OSAX_VERSION drifts between common.h and osax.rs",
     lambda r: _sub(r, "src/osax/common.h", r'(#define\s+OSAX_VERSION\s+)"[^"]*"', r'\1"9.9.9"'),
     [("regression", "osax.version-agreement")]),
    ("sa load signs the payload with the hardened runtime",
     lambda r: _edit(r, "src/sys/osax.rs", '.args(["-f", "-s", "-"])', '.args(["-f", "-o", "runtime", "-s", "-"])'),
     [("regression", "osax.install-signing")]),
    ("build.rs stops building the scripting addition for arm64e",
     lambda r: _edit(r, "build.rs", '"-arch", "arm64e"', '"-arch", "arm64"'),
     [("regression", "osax.build-archs")]),
    ("Cargo.lock lags behind Cargo.toml",
     lambda r: _sub(r, "Cargo.lock", r'(name = "rift-wm"\nversion = ")[^"]*"', r'\g<1>0.0.1-plus.1"'),
     [("regression", "versioning.lock-agrees"), ("regression", "versioning.release-agreement")]),
    ("a merge takes upstream's bare version",
     lambda r: _bump_both(r, "0.8.6"),
     [("regression", "versioning.fork-suffix")]),
    ("the version is bumped past what HEAD contains of upstream",
     lambda r: _bump_both(r, "0.9.0-plus.1"),
     [("regression", "versioning.upstream-base"), ("regression", "versioning.changelog-section")]),
    ("the version's CHANGELOG section is renamed",
     lambda r: _edit(r, "CHANGELOG.md", f"## [{_cargo_version_of(r)}]", f"## [{_cargo_version_of(r)}-renamed]"),
     [("regression", "versioning.changelog-section"), ("regression", "versioning.release-agreement")]),
    ("upstream's docs.yml comes back with a merge",
     lambda r: _write(r, ".github/workflows/docs.yml", DOCS_YML),
     [("review", "workflows.new-workflow"), ("regression", "workflows.hazard")]),
    ("release signing starts to depend on whether a secret is set",
     lambda r: _edit(r, ".github/workflows/release.yml", "MODE: ${{ vars.MACOS_SIGNING || 'adhoc' }}",
                     "MODE: ${{ secrets.APPLE_CERTIFICATE != '' && 'signed' || 'adhoc' }}"),
     [("regression", "workflows.signing-mode-source"), ("regression", "workflows.signing-decision")]),
    ("release.yml drops the hardened runtime",
     lambda r: _edit(r, ".github/workflows/release.yml", 'codesign --force --options runtime "${sign[@]}"',
                     'codesign --force "${sign[@]}"'),
     [("regression", "workflows.hardened-runtime"), ("regression", "workflows.signing-decision")]),
    ("release.yml overrides the signing identifier",
     lambda r: _edit(r, ".github/workflows/release.yml", 'codesign --force --options runtime "${sign[@]}"',
                     'codesign --force --options runtime --identifier git.acsandmann.rift "${sign[@]}"'),
     [("regression", "workflows.identifier-override")]),
    ("an unknown MACOS_SIGNING value no longer stops the run",
     lambda r: _edit(r, ".github/workflows/release.yml", "adhoc|signed|notarized) ;;", "adhoc|signed|notarized|*) ;;"),
     [("regression", "workflows.signing-decision")]),
    ("release.yml's checkout gets a second ref: (the v0.5.10 sync's bug)",
     lambda r: _edit(r, ".github/workflows/release.yml", "          ref: ${{ env.RELEASE_TAG }}\n",
                     "          ref: ${{ env.RELEASE_TAG }}\n          ref: ${{ github.ref }}\n"),
     [("regression", "workflows.duplicate-key")]),
    ("the release runner floats to macos-latest",
     lambda r: _edit(r, ".github/workflows/release.yml", "runs-on: macos-26", "runs-on: macos-latest"),
     [("regression", "workflows.hazard")]),
    ("the release archive loses rift altogether",
     lambda r: _edit(r, ".github/workflows/release.yml", "Rift.app rift-cli rift.default.toml",
                     "rift-cli rift.default.toml"),
     [("regression", "workflows.archive")]),
    ("Rift.app ships without bundle-app.sh's Info.plist check",
     lambda r: _edit(r, ".github/workflows/release.yml",
                     'scripts/bundle-app.sh dist/rift dist/Rift.app "${{ steps.version.outputs.version }}"',
                     "mkdir -p dist/Rift.app/Contents/MacOS && mv dist/rift dist/Rift.app/Contents/MacOS/"),
     [("regression", "workflows.archive-bundle")]),
    ("`just dev` replaces the executable inside the signed bundle",
     lambda r: _edit(r, "justfile", '        mv "$stage" "$keg/Rift.app"\n',
                     '        cp "$stage/Contents/MacOS/rift" "$keg/Rift.app/Contents/MacOS/rift"\n'),
     [("regression", "signing.just-dev-bundle-swap")]),
    ("tap.yml and release.yml disagree on the asset name",
     lambda r: _edit(r, ".github/workflows/tap.yml", 'ASSET="rift-plus-universal-macos-', 'ASSET="rift-universal-macos-'),
     [("regression", "workflows.asset-name")]),
    ("test.yml is deleted",
     lambda r: os.remove(os.path.join(r, ".github/workflows/test.yml")),
     [("regression", "workflows.required"), ("regression", "workflows.removed-workflow")]),
    ("the justfile formats with cargo fmt --all",
     lambda r: _sub(r, "justfile", r'echo "\$files" \| xargs rustfmt \+nightly --edition 2024 --unstable-features --skip-children\n',
                    "cargo +nightly fmt --all\n"),
     [("regression", "hygiene.fmt")]),
    ("the CI format gate loses --skip-children",
     lambda r: _edit(r, ".github/workflows/test.yml", "--skip-children --check", "--check"),
     [("regression", "hygiene.fmt")]),
    ("the CI format gate stops subtracting upstream's commits",
     lambda r: _edit(r, ".github/workflows/test.yml", "--no-merges --not --remotes=upstream", "--no-merges"),
     [("regression", "hygiene.fmt-subtraction")]),
    ("README.md grows into a manual",
     lambda r: _write(r, "README.md", read(os.path.join(r, "README.md")) + "\n" + "Prose that belongs in docs/. " * 150),
     [("regression", "hygiene.readme-size")]),
    ("README.md loses the fork's install line",
     lambda r: _edit(r, "README.md", "brew install performave/tap/rift-plus", "brew install rift"),
     [("regression", "hygiene.readme-install")]),
    ("a docs/ link points at a file that is gone",
     lambda r: _edit(r, "docs/development.md", "(display-churn.md)", "(display-churn-gone.md)"),
     [("regression", "hygiene.broken-links")]),
    ("a docs/ link points at a heading that is gone",
     lambda r: _edit(r, "docs/development.md", "(ci-setup.md#signing-modes)", "(ci-setup.md#signing-mode)"),
     [("regression", "hygiene.broken-links")]),
    ("src/osax/LICENSE-yabai is dropped",
     lambda r: os.remove(os.path.join(r, "src/osax/LICENSE-yabai")),
     [("regression", "hygiene.license"), ("regression", "osax.sources")]),
    ("the bundle identifier becomes upstream's",
     lambda r: _edit(r, "assets/Info.plist", "com.performave.rift-plus", "git.acsandmann.rift"),
     [("regression", "signing.bundle-identifier-changed")]),
    ("the justfile signs ad-hoc",
     lambda r: _sub(r, "justfile", r'(identity := env\("RIFT_CODESIGN_IDENTITY", )"[^"]*"', r'\1"-"'),
     [("regression", "signing.identity-adhoc")]),
    ("rift.rs embeds an Info.plist placeholder unexpanded",
     lambda r: _embed_plist_unexpanded(r),
     [("regression", "signing.info-plist-placeholder")]),
]


def _embed_plist_unexpanded(root):
    """The hazard the placeholder rule guards, made whichever way the tree
    stands. Since the v0.8.6 merge, assets/Info.plist carries `@VERSION@` and
    rift.rs embeds the copy build.rs expands into OUT_DIR, so the way back to
    the hazard is rift.rs embedding the asset itself; before it, the plist had
    no placeholder to leak."""
    rift_rs = "src/bin/rift.rs"
    expanded = 'concat!(env!("OUT_DIR"), "/Info.plist")'
    if expanded in (read(os.path.join(root, rift_rs)) or ""):
        _edit(root, rift_rs, expanded, 'concat!(env!("CARGO_MANIFEST_DIR"), "/assets/Info.plist")')
    if "@VERSION@" not in (read(os.path.join(root, "assets", "Info.plist")) or ""):
        _edit(root, "assets/Info.plist", "<key>CFBundleName</key>",
              "<key>CFBundleVersion</key>\n\t<string>@VERSION@</string>\n\t<key>CFBundleName</key>")


def _upstream_overlay(root):
    """What `git checkout --theirs` on every workflow and Info.plist conflict
    of the v0.8.6 merge would leave. Needs upstream's blobs locally."""
    names = ["docs.yml", "release.yml", "rust.yml", "tag.yml"]
    for name in names:
        rc, text, err = run(["git", "-C", REPO, "show", f"v0.8.6:.github/workflows/{name}"], env=git_env())
        if rc != 0:
            raise SelftestError(f"upstream v0.8.6 {name} is not available locally")
        _write(root, f".github/workflows/{name}", text)
    rc, text, _ = run(["git", "-C", REPO, "show", "v0.8.6:assets/Info.plist"], env=git_env())
    if rc != 0:
        raise SelftestError("upstream v0.8.6 assets/Info.plist is not available locally")
    _write(root, "assets/Info.plist", text)


# Upstream's Info.plist placeholders are not among these since the v0.8.6
# merge took 92e086d3's version stamp: rift.rs embeds the plist build.rs
# expands, upstream's or this fork's, so a placeholder no longer reaches the
# binary. The case above still proves the rule fires when one would.
UPSTREAM_EXPECTED = [("review", "workflows.new-workflow"), ("regression", "workflows.hazard"),
                     ("regression", "workflows.signing-mode-source"), ("regression", "workflows.hardened-runtime"),
                     ("regression", "workflows.identifier-override"), ("regression", "workflows.asset-name"),
                     ("regression", "hygiene.fmt"), ("regression", "signing.bundle-identifier-changed"),
                     ("error", "workflows.signing-emulation")]


def baseline_cases(base):
    """Mutations of a recorded baseline: (name, baseline', current', expected)."""
    cases = []
    b = copy.deepcopy

    def case(name, expected, base_edit=None, cur_edit=None, quiet_otherwise=False):
        old, new = b(base), b(base)
        try:
            if base_edit:
                base_edit(old)
            if cur_edit:
                cur_edit(new)
        except (KeyError, TypeError, IndexError) as error:
            cases.append((name, None, None, f"baseline lacks what this case mutates ({error!r})", quiet_otherwise))
            return
        cases.append((name, old, new, expected, quiet_otherwise))

    rift = (base.get("binaries") or {}).get("rift") or {}
    version = (base.get("versioning") or {}).get("cargo_version")
    if rift.get("present"):
        case("rift stops linking a framework", [("review", "binaries.dylibs")],
             base_edit=lambda d: d["binaries"]["rift"]["dylibs"].append(
                 "/System/Library/Frameworks/Fake.framework/Versions/A/Fake"))
        case("rift doubles in size", [("review", "binaries.size")],
             base_edit=lambda d: d["binaries"]["rift"].update(size_kib=max(1, d["binaries"]["rift"]["size_kib"] // 2)))
        case("a command disappears from rift", [("regression", "binaries.help-removed")],
             base_edit=lambda d: d["binaries"]["help"]["rift"].update({"execute retired-command": "Retired"}))
        case("a command's help text changes", [("review", "binaries.help-changed")],
             cur_edit=lambda d: d["binaries"]["help"]["rift"].update(
                 {"query": d["binaries"]["help"]["rift"]["query"] + "\nA new line"}))
        case("rift-cli grows a command rift lacks", [("regression", "binaries.help-alias")],
             cur_edit=lambda d: d["binaries"]["help"]["rift-cli"].update({"only-in-cli": "Usage: rift-cli only-in-cli"}))
        case("rift --version loses the fork suffix", [("regression", "binaries.version-format")],
             cur_edit=lambda d: d["binaries"]["rift"].update(version_line="rift 0.8.6+0123456789ab"))
        case("rift --version disagrees with git", [("regression", "binaries.version-agreement")],
             cur_edit=lambda d: d["binaries"]["rift"].update(version_line=f"rift {version}+000000000000"))
        case("the embedded Info.plist keeps a placeholder", [("regression", "binaries.info-plist-placeholder")],
             cur_edit=lambda d: d["binaries"]["rift"]["info_plist"].update(CFBundleVersion="@VERSION@"))
    if "build" in base:
        case("new compiler warnings", [("review", "build.check.warnings")],
             cur_edit=lambda d: d["build"]["check"].update(
                 warnings=3, warnings_unique=3, warning_kinds={"dead_code": 3},
                 warning_list=["dead_code src/x.rs: function `a` is never used"]))
        case("a build script from another checkout is reused (an environment fault)", [("error", "build.check")],
             cur_edit=lambda d: d["build"]["check"].update(ok=False, foreign_build_script="<tmp>/other-tree",
                                                         errors=["error: failed to run custom build command"]))
        case("the tree stops compiling", [("regression", "build.check")],
             cur_edit=lambda d: d["build"]["check"].update(ok=False, errors=["error[E0658]: use of unstable library feature `atomic_try_update`"]))
    if "versioning" in base:
        case("the release profile starts stripping", [("regression", "versioning.release-stripped")],
             base_edit=lambda d: d["versioning"]["profiles"]["release"].update(strip="false"),
             cur_edit=lambda d: d["versioning"]["profiles"]["release"].update(strip="true"))
    if "osax" in base:
        case("build.rs starts baking CARGO_MANIFEST_DIR in", [("regression", "osax.manifest-dir")],
             base_edit=lambda d: d["osax"].update(build_rs_bakes_manifest_dir=False),
             cur_edit=lambda d: d["osax"].update(build_rs_bakes_manifest_dir=True))
    payload = ((base.get("osax") or {}).get("artefacts") or {}).get("payload")
    if payload:
        case("the payload carries a hardened-runtime certificate signature", [("regression", "osax.artefact-signature")],
             cur_edit=lambda d: d["osax"]["artefacts"]["payload"]["slices"]["arm64e"].update(signature={
                 "signed": True, "adhoc": False, "runtime": True, "team": "ABCDE12345",
                 "authority": ["Apple Development: someone (ABCDE12345)"], "flags": ["runtime"]}))
    just_dev = (base.get("signing") or {}).get("just_dev") or {}
    bundle = (base.get("signing") or {}).get("bundle_identifier")
    if just_dev.get("requirement") and bundle:
        case("the designated requirement changes", [("regression", "signing.dr-changed"), ("regression", "signing.dr-identifier")],
             cur_edit=lambda d: d["signing"]["just_dev"].update(
                 requirement=d["signing"]["just_dev"]["requirement"].replace(bundle, "git.acsandmann.rift")))
        case("the requirement is pinned to a cdhash", [("regression", "signing.dr-cdhash")],
             cur_edit=lambda d: d["signing"]["just_dev"].update(requirement='cdhash H"' + "0" * 40 + '"'))
    if "workflows" in base:
        case("a new workflow hazard appears", [("regression", "workflows.hazard")],
             cur_edit=lambda d: d["workflows"]["hazards"].append(
                 {"file": "docs.yml", "kind": "upstream-infra", "detail": "dispatch -> acsandmann/rift-docs"}))
    if "toolchain" in base:
        case("only the toolchain changes (reported, never failing)", [("info", "toolchain.rustc.release")],
             cur_edit=lambda d: d["toolchain"]["rustc"].update(release="1.100.0"), quiet_otherwise=True)
    return cases


def _expect(findings, expected):
    return [e for e in expected if not any(x["severity"] == e[0] and x["id"] == e[1] for x in findings.items)]


def _failing(findings):
    return findings.of("regression") + findings.of("error") + findings.of("review")


def binary_cases(tmp):
    """Real files, really signed: an ad-hoc copy of the built rift, and copies
    of build.rs's payload signed or thinned the wrong way."""
    out = []
    rift = os.path.join(REPO, "target", "release-fast", "rift")
    # build/<package>-<hash>/out until cargo 1.100, build/<package>/<hash>/out
    # from it on.
    build = os.path.join(REPO, "target", "release-fast", "build")
    payloads = sorted(
        (os.path.getmtime(p), p) for pattern in ("*", os.path.join("*", "*"))
        for p in glob.glob(os.path.join(build, pattern, "out", "payload")))
    ctx = Ctx(static=False, quiet=True)
    try:
        if os.path.exists(rift):
            copy_path = os.path.join(tmp, "rift-adhoc")
            shutil.copy2(rift, copy_path)
            rc, _, err = run(["codesign", "--force", "--sign", "-", copy_path], timeout=60)
            f = Findings()
            _requirement_rules(designated_requirement(copy_path), "com.performave.rift-plus", f, "ad-hoc")
            out.append(("an ad-hoc signed rift has a cdhash requirement", f, [("regression", "signing.dr-cdhash")]))
        else:
            out.append(("an ad-hoc signed rift has a cdhash requirement", None, "no target/release-fast/rift"))
        if payloads:
            payload = payloads[-1][1]
            f = Findings()
            _artefact_rules("payload", osax_artefact(ctx, payload, "payload"), f)
            out.append(("control: build.rs's payload as built", f, []))
            hardened = os.path.join(tmp, "payload-hardened")
            shutil.copy2(payload, hardened)
            run(["codesign", "--force", "--sign", "-", "--options", "runtime", hardened], timeout=60)
            f = Findings()
            _artefact_rules("payload", osax_artefact(ctx, hardened, "payload"), f)
            out.append(("a payload signed with the hardened runtime", f, [("regression", "osax.artefact-signature")]))
            thin = os.path.join(tmp, "payload-thin")
            run(["lipo", payload, "-remove", "arm64e", "-output", thin], timeout=60)
            f = Findings()
            _artefact_rules("payload", osax_artefact(ctx, thin, "payload"), f)
            out.append(("a payload without its arm64e slice", f, [("regression", "osax.artefact-arch")]))
        else:
            out.append(("payload signature and architecture cases", None, "no payload under target/release-fast/build"))
    finally:
        ctx.cleanup()
    return out


def cmd_selftest(args):
    print("build-release --selftest")
    tmp = tempfile.mkdtemp(prefix="rift-build-release-selftest-")
    results = []
    sections = ["osax", "signing", "versioning", "workflows", "hygiene"]

    def collect(root):
        ctx = Ctx(root=root, git_root=REPO, static=True, quiet=True)
        try:
            return collect_all(ctx, sections), ctx
        finally:
            ctx.cleanup()

    def judge(base, cur, ctx):
        f = Findings()
        apply_rules(cur, f, ctx)
        compare(base, cur, f)
        return f

    def record(name, f, expected, quiet_otherwise=False):
        if f is None:
            results.append(("skip", name, expected))
            print(f"  skip  {name}: {expected}")
            return
        missing = _expect(f, expected)
        noisy = quiet_otherwise and _failing(f)
        ok = not missing and not noisy and (expected or not _failing(f))
        results.append(("pass" if ok else "FAIL", name, None))
        print(f"  {'pass' if ok else 'FAIL'}  {name}")
        if not ok:
            for sev, fid in missing:
                print(f"          expected {sev} [{fid}], not reported")
            for x in (_failing(f) if (noisy or not expected) else [])[:8]:
                print(f"          unexpected {x['severity']} [{x['id']}] {x['message'][:140]}")
            if missing:
                for x in f.items[:12]:
                    print(f"          got {x['severity']} [{x['id']}] {x['message'][:120]}")

    try:
        print("mutated copies of the tree")
        control_root = os.path.join(tmp, "control")
        copy_tracked_tree(control_root)
        control, ctx = collect(control_root)
        record("control: an unmodified copy of the tree", judge(control, control, ctx), [])
        cases = list(STATIC_CASES) + [("upstream v0.8.6's workflows and Info.plist, taken wholesale",
                                       _upstream_overlay, UPSTREAM_EXPECTED)]
        for n, (name, mutate, expected) in enumerate(cases):
            root = os.path.join(tmp, f"case-{n:02d}")
            copy_tracked_tree(root)
            try:
                mutate(root)
            except (SelftestError, OSError) as error:
                record(name, None, f"could not mutate: {error}")
                continue
            cur, ctx = collect(root)
            f = judge(control, cur, ctx)
            record(name, f, expected)
            if mutate is _upstream_overlay and not _expect(f, expected):
                for x in f.of("regression")[:12]:
                    print(f"          {x['id']}: {x['message'][:150]}")
            if not args.keep:
                shutil.rmtree(root, ignore_errors=True)

        folder = newest_baseline()
        print(f"mutated copies of the newest baseline ({os.path.relpath(folder, HERE) if folder else 'none'})")
        if folder:
            base, _ = load_baseline(folder)
            ctx = Ctx(static=False, quiet=True)
            f = Findings()
            apply_rules(base, f, ctx)
            compare(base, base, f)
            # The certificate's days-left is the one rule that reads the clock.
            f.items = [x for x in f.items if x["id"] != "signing.certificate-expiry"]
            record("control: the baseline against itself", f, [])
            for name, old, new, expected, quiet in baseline_cases(base):
                if old is None:
                    record(name, None, expected)
                    continue
                f = Findings()
                apply_rules(new, f, ctx)
                compare(old, new, f)
                f.items = [x for x in f.items if x["id"] != "signing.certificate-expiry"]
                record(name, f, expected, quiet)
            ctx.cleanup()
        else:
            record("baseline mutations", None, "no baseline recorded yet")

        print("real binaries, signed and thinned on purpose")
        for name, f, expected in binary_cases(tmp):
            record(name, f, expected)
    finally:
        if args.keep:
            print(f"kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in results if r[0] == "FAIL"]
    skipped = [r for r in results if r[0] == "skip"]
    passed = [r for r in results if r[0] == "pass"]
    print(f"\nbuild-release --selftest: {len(passed)} passed, {len(failed)} failed, {len(skipped)} skipped")
    return 1 if failed else 0


# ---------------------------------------------------------------- main

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Record and compare everything about building, signing, versioning and releasing "
                    "rift that cargo test cannot see. See README.md.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true",
                      help="record baseline/<git describe --tags --always --dirty>/")
    mode.add_argument("--check", action="store_true", help="compare against the newest baseline")
    mode.add_argument("--selftest", action="store_true", help="prove the checks fail on mutated copies")
    parser.add_argument("--static", action="store_true",
                        help="files and git only: no cargo, no built binaries, no keychain")
    parser.add_argument("--sections", help="comma-separated subset of " + ", ".join(SECTIONS))
    parser.add_argument("--worktree", action="store_true",
                        help="measure a clean detached worktree of HEAD instead of the shared checkout")
    parser.add_argument("--toolchain", help="build with cargo +TOOLCHAIN (its own target directory)")
    parser.add_argument("--also-check-toolchain", action="append", metavar="TOOLCHAIN",
                        help="also record whether `cargo +TOOLCHAIN check --all-targets` passes (repeatable)")
    parser.add_argument("--against", metavar="NAME", help="compare with baseline/NAME rather than the newest")
    parser.add_argument("--out", metavar="DIR", help="with --check, also write this run's recording to DIR")
    parser.add_argument("--force", action="store_true", help="with --baseline, record even if rules fail")
    parser.add_argument("--keep", action="store_true", help="with --selftest, keep the mutated copies")
    args = parser.parse_args(argv)
    if args.selftest:
        return cmd_selftest(args)
    if args.baseline:
        return cmd_baseline(args)
    return cmd_check(args)


if __name__ == "__main__":
    sys.exit(main())
