#!/usr/bin/env python3
"""
cli-contract: the contract of every rift command-line surface.

Every script that drives rift -- the hotkeys in the config, sketchybar hooks,
chaos.py and the other harnesses -- parses `rift query` JSON, greps `execute`
replies for "success", reads subscription payloads and relies on bad input
exiting non-zero. The upstream merge replaces the IPC underneath all of them.
This records how the build running in the VM guest answers on each of those
surfaces, so that after the merge the lead can see, field by field and flag by
flag, what moved and decide per field whether to adapt the scripts or put the
old shape back.

Host side (needs scripts/vm-ssh; everything but --static also takes the VM
lock through scripts/vm-exec, honouring HX_LOCK_WAIT, default 3600):

  harness/cli-contract/run.py --baseline   record baseline/<rift --version>/
  harness/cli-contract/run.py --check      compare with the newest baseline
  harness/cli-contract/run.py --selftest   prove the comparison can fail
      --static            read-only probes only: no lock, no exercise
      --exercise-json F   reuse an exercise result instead of running one
      --against DIR       compare with this baseline instead of LATEST

Guest side, run by the host side (not for direct use):

  python3 - --collect < run.py             read-only probes, JSON on stdout
  scripts/vm-exec harness/cli-contract/run.py --exercise
                                           the mutating run, under the lock

The guest runs Python 3.9, so nothing here may use newer syntax.
"""

import argparse
import copy
import difflib
import hashlib
import json
import os
import random
import re
import select
import subprocess
import sys
import tempfile
import time

# ------------------------------------------------------------------ places

try:
    THIS = os.path.abspath(__file__)
except NameError:  # piped into the guest's python3 over SSH
    THIS = None
HERE = os.path.dirname(THIS) if THIS and os.path.exists(THIS) else os.getcwd()
REPO = os.path.dirname(os.path.dirname(HERE))
BASELINES = os.path.join(HERE, "baseline")
VM_SSH = os.path.join(REPO, "scripts", "vm-ssh")
VM_EXEC = os.path.join(REPO, "scripts", "vm-exec")

GHOME = os.path.expanduser("~")
GBIN = os.path.join(GHOME, "rift-harness", "bin")
CLI = os.path.join(GBIN, "rift-cli")
GOUT = "/tmp/cli-contract"
# Kept across a guest reboot, unlike /tmp. The one file the exercise ever
# overwrites that is not its own is the guest's hand-commented config.toml
# (`execute config save` writes the runtime config over it), so the original
# waits here until its bytes are back.
GJOURNAL = os.path.join(GHOME, "rift-harness", "cli-contract-restore")
GCONFIG = os.path.join(GHOME, ".config", "rift", "config.toml")
GLAYOUT = os.path.join(GHOME, ".rift", "layout.ron")
GPLIST = os.path.join(GHOME, "Library", "LaunchAgents", "rift-harness.plist")
# A client told to look for this name finds no rift, so an invocation that
# unexpectedly passes validation fails with "not registered" instead of
# reaching the guest's rift. That is what lets every invalid invocation run
# concurrently with other harnesses: none of them can mutate anything, and the
# answer still says how far the input got.
BOGUS_SERVICE = "com.example.cli-contract.unregistered"
CHECK_OUT = "/tmp/cli-contract-check"


def jdump(obj):
    return json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False) + "\n"


def say(msg=""):
    print(msg, flush=True)


UUID_RE = re.compile(r"\b[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\b")
PANIC_RE = re.compile(r"^thread '([^']*)'(?: \(\d+\))? panicked at ([^:]+):\d+:\d+:?\s*$")


# Where a run-specific number may stand in a message. A desktop id is a small
# number ("desktop 5"), so it is only ever replaced next to the word naming
# it -- never as a bare number, which would eat "between 0 and 5".
CONTEXTS = {
    "space": (r"(?<=desktop )%s\b", r"(?<=space )%s\b", r"(?<=SpaceId\()%s(?=\))", r"(?<=space_id: )%s\b"),
    "wsid": (r"(?<=WindowServerId\()%s(?=\))", r"(?<=window server id )%s\b", r"(?<=wsid=)%s\b"),
    "pid": (r"(?<=pid: )%s\b", r"(?<=pid=)%s\b"),
}


def norm_text(text, volatile=None):
    """Strip what differs between runs, never what differs between builds.

    `volatile` maps raw text to a placeholder; a key of the form
    `kind:value` (kind in CONTEXTS) is replaced only in that kind's contexts,
    any other key wherever it stands as a whole word.
    """
    text = text.replace(GHOME, "~")
    text = UUID_RE.sub("<UUID>", text)
    for raw in sorted(volatile or {}, key=len, reverse=True):
        kind, _, value = raw.partition(":")
        if kind in CONTEXTS and value.isdigit():
            for pattern in CONTEXTS[kind]:
                text = re.sub(pattern % re.escape(value), volatile[raw], text)
        else:
            text = re.sub(r"(?<![\w.])" + re.escape(raw) + r"(?![\w.])", volatile[raw], text)
    return text.strip()


def describe_stderr(err, volatile=None):
    """What a failure said, in a form two builds can be compared on.

    A server-side error arrives as pretty-printed JSON, so its first line is a
    lone brace; the message inside is the part worth keeping. A client panic
    names a source line that moves with every edit, so only the file stays.
    """
    lines = [line for line in (err or "").splitlines() if line.strip()]
    if not lines:
        return {}
    try:
        value = json.loads(err)
    except ValueError:
        value = None
    if isinstance(value, dict):
        out = {"json_keys": sorted(value)}
        if isinstance(value.get("message"), str):
            out["message"] = norm_text(value["message"], volatile)
        return out
    m = PANIC_RE.match(lines[0].strip())
    if m:
        return {"panic": "thread '%s' panicked at %s" % (m.group(1), m.group(2)),
                "message": norm_text(lines[1] if len(lines) > 1 else "", volatile)}
    return {"first": norm_text(lines[0], volatile)}


# =================================================================== shapes
#
# A shape is flat: canonical JSON path -> {"types": [...], "optional": bool,
# "values": [...]}. Paths read `$`, `.key`, `[]` for array items and `{*}` for
# the values of a map whose keys are data (workspace ids, display uuids). A
# container tree's `children` fold back into the node that holds them, so a
# tree three deep and a tree five deep have the same shape. Values are kept
# only for the few string fields that are enumerations (layout modes, roles,
# layout kinds, node types, event types, health); never ids, frames or titles.

ENUM_LEAVES = {"mode", "layout_mode", "layout_kind", "role", "node_type", "pending_split",
               "type", "health", "container_kind"}
ENUM_PATHS = {"$.checks[].name"}
IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
SEG_RE = re.compile(r"^(.*?)(\.[A-Za-z0-9_*-]+|\[\]|\{\*\})$")

# Per query form: which paths are maps keyed by data, which are opaque (their
# contents are configuration content rather than contract), and whether
# enumerations are kept at all. `config get` keeps none: its strings are the
# guest's own settings.
FORM_OPTS = {
    "query metrics": {"dynamic": ["$.workspace_stats"]},
    "config get": {"enums": False, "opaque": ["$.key_specs[]", "$.keys[]"],
                   "dynamic": ["$.settings.layout.gaps.per_display"]},
}


def kind_of(v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    if isinstance(v, list):
        return "array"
    if isinstance(v, dict):
        return "object"
    return type(v).__name__


def child_path(path, key):
    return path + "." + key


def item_path(path):
    if path.endswith(".children"):
        return path[: -len(".children")]
    return path + "[]"


def parent_path(path):
    m = SEG_RE.match(path)
    return m.group(1) if m else None


def is_enum_path(path):
    if path in ENUM_PATHS:
        return True
    m = re.search(r"\.([A-Za-z0-9_]+)$", path)
    return bool(m and m.group(1) in ENUM_LEAVES)


def shape_of_many(samples, enums=True, opaque=(), dynamic=()):
    acc = {}

    def node(path):
        n = acc.get(path)
        if n is None:
            n = acc[path] = {"types": set(), "objs": 0, "keys": {}, "values": set(), "dynamic": False}
        return n

    def visit(v, path):
        n = node(path)
        k = kind_of(v)
        n["types"].add(k)
        if path in opaque:
            return
        if k == "object":
            if path in dynamic or (v and not all(IDENT_RE.match(key) for key in v)):
                n["dynamic"] = True
                for x in v.values():
                    visit(x, path + "{*}")
                return
            n["objs"] += 1
            for key, x in v.items():
                n["keys"][key] = n["keys"].get(key, 0) + 1
                visit(x, child_path(path, key))
        elif k == "array":
            for x in v:
                visit(x, item_path(path))
        elif k == "str" and enums and is_enum_path(path):
            n["values"].add(v)

    for sample in samples:
        visit(sample, "$")
    out = {}
    for path, n in acc.items():
        e = {"types": sorted(n["types"])}
        if n["values"]:
            e["values"] = sorted(n["values"])
        if n["dynamic"]:
            e["dynamic"] = True
        out[path] = e
    for path, n in acc.items():
        for key, count in n["keys"].items():
            if count < n["objs"]:
                out[child_path(path, key)]["optional"] = True
    return out


def form_shape(form, samples):
    return shape_of_many(samples, **FORM_OPTS.get(form, {}))


def union_shapes(shapes):
    out = {}
    for shape in shapes:
        for path, e in (shape or {}).items():
            u = out.setdefault(path, {"types": set(), "values": set(), "dynamic": False})
            u["types"].update(e.get("types", []))
            u["values"].update(e.get("values", []))
            u["dynamic"] = u["dynamic"] or bool(e.get("dynamic"))
    out2 = {}
    for p, u in out.items():
        e = {"types": sorted(u["types"])}
        if u["values"]:
            e["values"] = sorted(u["values"])
        if u["dynamic"]:
            e["dynamic"] = True
        out2[p] = e
    return out2


def under(path, ancestor):
    return path != ancestor and (path.startswith(ancestor + ".") or path.startswith(ancestor + "[")
                                 or path.startswith(ancestor + "{"))


# ================================================================= findings

REG, REV = "REGRESSION", "REVIEW"


def finding(sev, area, subject, msg):
    return {"sev": sev, "area": area, "subject": subject, "msg": msg}


def fmt_types(types):
    return "|".join(types) if types else "(none)"


def compare_shapes(area, subject, base, cur, strict=True, doc=None):
    """Findings between two flat shapes of the same probe.

    `strict` is for probes taken in a state the exercise built itself: there
    a field the baseline saw and the current build does not is missing, not
    unlucky. Read-only probes of whatever the guest happens to hold are
    compared with `strict=False`, which reports only what falls outside the
    baseline's vocabulary -- a new field, a new type, a new value.
    """
    out = []
    base, cur = base or {}, cur or {}
    gone = sorted(p for p in base if p not in cur)
    new = sorted(p for p in cur if p not in base)
    if strict:
        for p in gone:
            par = parent_path(p)
            if par in base and par not in cur:
                continue  # reported at the ancestor
            nested = sum(1 for q in gone if under(q, p))
            extra = " (and %d nested)" % nested if nested else ""
            if par is not None and par in cur:
                # The parent's type change says it.
                if p.endswith("[]") and "array" not in cur[par]["types"]:
                    continue
                if not p.endswith("[]") and "object" not in cur[par]["types"]:
                    continue
            if p.endswith("[]"):
                out.append(finding(REG, area, subject, "`%s` had elements in the baseline and has none now%s"
                                   % (par, extra)))
            else:
                out.append(finding(REG, area, subject, "missing field `%s` (was %s)%s"
                                   % (p, fmt_types(base[p]["types"]), extra)))
    for p in new:
        par = parent_path(p)
        if par is not None and par not in base:
            continue
        nested = sum(1 for q in new if under(q, p))
        extra = " (and %d nested)" % nested if nested else ""
        note = ""
        if doc is not None:
            note = " [documented in the protocol]" if p in doc else " [not in the protocol types]"
        out.append(finding(REV, area, subject, "new field `%s` (%s)%s%s"
                           % (p, fmt_types(cur[p]["types"]), extra, note)))
    for p in sorted(set(base) & set(cur)):
        b, c = base[p], cur[p]
        bt, ct = set(b.get("types", [])), set(c.get("types", []))
        bnn, cnn = bt - {"null"}, ct - {"null"}
        added, removed = cnn - bnn, bnn - cnn
        if added and bnn:
            out.append(finding(REG, area, subject, "type of `%s` changed: %s -> %s"
                               % (p, fmt_types(sorted(bt)), fmt_types(sorted(ct)))))
        elif added:
            out.append(finding(REV, area, subject, "`%s` now carries a value: %s -> %s"
                               % (p, fmt_types(sorted(bt)), fmt_types(sorted(ct)))))
        if strict and removed and not added:
            sev = REG if not cnn else REV
            what = "now always null" if not cnn else "no longer observed as %s" % fmt_types(sorted(removed))
            out.append(finding(sev, area, subject, "`%s` %s (was %s)" % (p, what, fmt_types(sorted(bt)))))
        if "null" in ct and "null" not in bt:
            declared = doc is not None and p in doc
            allowed = declared and ("null" in doc[p]["types"] or "any" in doc[p]["types"])
            # A null the protocol declares, seen in whatever the guest holds
            # (an app with no bundle id), is the guest's state, not news.
            if strict or not allowed:
                sev = REG if declared and not allowed else REV
                out.append(finding(sev, area, subject, "`%s` is now nullable (%s -> %s)"
                                   % (p, fmt_types(sorted(bt)), fmt_types(sorted(ct)))))
        elif strict and "null" in bt and "null" not in ct and cnn:
            out.append(finding(REV, area, subject, "`%s` is no longer null in this state (%s -> %s)"
                               % (p, fmt_types(sorted(bt)), fmt_types(sorted(ct)))))
        if strict and c.get("optional") and not b.get("optional"):
            out.append(finding(REV, area, subject, "`%s` is now sometimes absent" % p))
        bv, cv = set(b.get("values", [])), set(c.get("values", []))
        for v in sorted(cv - bv):
            out.append(finding(REV, area, subject, "`%s` has a new value %r" % (p, v)))
        if strict:
            for v in sorted(bv - cv):
                out.append(finding(REG, area, subject, "`%s` no longer takes the value %r" % (p, v)))
        if bool(b.get("dynamic")) != bool(c.get("dynamic")):
            out.append(finding(REV, area, subject, "`%s` %s a map keyed by data"
                               % (p, "became" if c.get("dynamic") else "is no longer")))
    return out


# ============================================================== help trees

SECTION_RE = re.compile(r"^(Usage|Commands|Arguments|Options):\s*(.*)$")
TAG_RE = re.compile(r"\[(default|possible values|aliases|env): ([^\]]*)\]")


def parse_help(text):
    """clap's `-h` page as structure: what a script can rely on, not layout."""
    about, usage, items = [], [], {"Commands": [], "Arguments": [], "Options": []}
    section, item = None, None
    for raw in text.replace("\r", "").split("\n"):
        line = raw.rstrip()
        m = SECTION_RE.match(line)
        if m:
            section, item = m.group(1), None
            if section == "Usage" and m.group(2).strip():
                usage.append(m.group(2).strip())
            continue
        if section is None:
            about.append(line.strip())
            continue
        if not line.strip():
            if section == "Usage":
                section = "Usage-done"
            continue
        indent = len(line) - len(line.lstrip(" "))
        if section == "Usage":
            usage.append(line.strip())
            continue
        if section not in items:
            continue
        if indent > 6 and item is not None:
            item["desc"].append(line.strip())
            continue
        parts = re.split(r"\s{2,}", line.strip(), 1)
        item = {"head": parts[0], "desc": [parts[1]] if len(parts) > 1 else []}
        items[section].append(item)

    def desc_of(it):
        d = " ".join(x for x in it["desc"] if x)
        tags = {k: v for k, v in TAG_RE.findall(d)}
        d = re.sub(r"\s+", " ", TAG_RE.sub("", d)).strip()
        return d, tags

    usage_text = re.sub(r"^(rift-cli|rift)\b", "<BIN>", " | ".join(usage))
    page = {"about": re.sub(r"\s+", " ", " ".join(x for x in about if x)).strip(),
            "usage": usage_text, "commands": {}, "arguments": [], "options": {}}
    for it in items["Commands"]:
        d, _ = desc_of(it)
        page["commands"][it["head"]] = d
    for it in items["Arguments"]:
        d, tags = desc_of(it)
        head = it["head"]
        page["arguments"].append({
            "name": head.strip("<>[]."),
            "required": head.startswith("<"),
            "variadic": head.endswith("..."),
            "about": d,
            "default": tags.get("default"),
            "possible": [v.strip() for v in tags["possible values"].split(",")] if "possible values" in tags else None,
        })
    required_part = re.sub(r"\[[^\]]*\]", "", usage_text)
    for it in items["Options"]:
        d, tags = desc_of(it)
        head = it["head"]
        longs = re.findall(r"--([A-Za-z0-9][\w-]*)", head)
        shorts = re.findall(r"(?:^|[\s,])-([A-Za-z0-9])\b", head)
        values = re.findall(r"<[^>]+>", head)
        key = "--" + longs[0] if longs else "-" + (shorts[0] if shorts else head)
        page["options"][key] = {
            "short": "-" + shorts[0] if shorts else None,
            "value": " ".join(values) if values else None,
            "required": bool(longs) and re.search(r"(?<![\w-])--" + re.escape(longs[0]) + r"(?![\w-])",
                                                  required_part) is not None,
            "about": d,
            "default": tags.get("default"),
            "possible": [v.strip() for v in tags["possible values"].split(",")] if "possible values" in tags else None,
            "aliases": tags.get("aliases"),
        }
    return page


def page_name(binname, path):
    return (binname + " " + path).strip()


def compare_help(base_trees, cur_trees):
    out = []
    for binname in sorted(set(base_trees) | set(cur_trees)):
        b, c = base_trees.get(binname), cur_trees.get(binname)
        if b is None or c is None:
            out.append(finding(REG if c is None else REV, "help", binname,
                               "binary %s" % ("gone from the guest" if c is None else "new")))
            continue
        out.extend(_compare_page(binname, "", "", b, c))
    return dedupe_across_bins(out)


def _pair_renames(gone, new, bcmds, ccmds):
    """Match a vanished subcommand to a new one by what its help says it does."""
    pairs = []
    new = list(new)
    for g in gone:
        best, score = None, 0.0
        for n in new:
            s = difflib.SequenceMatcher(None, bcmds[g], ccmds[n]).ratio() if bcmds[g] or ccmds[n] else 0.0
            s = max(s, 0.6 if bcmds[g] and bcmds[g] == ccmds[n] else 0.0)
            if s > score:
                best, score = n, s
        if best is not None and score >= 0.6:
            pairs.append((g, best))
            new.remove(best)
    return pairs


def _compare_page(binname, bpath, cpath, btree, ctree):
    out = []
    bp, cp = btree.get(bpath), ctree.get(cpath)
    subject = page_name(binname, cpath or bpath)
    if bp is None or cp is None:
        return out
    if bp.get("exit") != cp.get("exit"):
        out.append(finding(REG, "help", subject, "`-h` exit status %s -> %s" % (bp.get("exit"), cp.get("exit"))))
    bcmds = {k: v for k, v in bp["commands"].items() if k != "help"}
    ccmds = {k: v for k, v in cp["commands"].items() if k != "help"}
    gone = sorted(set(bcmds) - set(ccmds))
    new = sorted(set(ccmds) - set(bcmds))
    pairs = _pair_renames(gone, new, bcmds, ccmds)
    renamed_from = {g for g, _ in pairs}
    renamed_to = {n for _, n in pairs}
    for g, n in pairs:
        out.append(finding(REG, "help", subject, "subcommand `%s` renamed to `%s`? (old name gone; help: %r)"
                           % (g, n, bcmds[g])))
    for g in gone:
        if g not in renamed_from:
            out.append(finding(REG, "help", subject, "subcommand `%s` removed (help was: %r)" % (g, bcmds[g])))
    for n in new:
        if n not in renamed_to:
            out.append(finding(REV, "help", subject, "new subcommand `%s` (%r)" % (n, ccmds[n])))
    for name in sorted(set(bcmds) & set(ccmds)):
        if bcmds[name] != ccmds[name]:
            out.append(finding(REV, "help", subject, "description of `%s` changed: %r -> %r"
                               % (name, bcmds[name], ccmds[name])))
    before = len(out)
    if bp["about"] != cp["about"] and bpath:
        out.append(finding(REV, "help", subject, "about text changed: %r -> %r" % (bp["about"], cp["about"])))
    # Positionals are the contract a script's argv depends on: order and arity.
    bpos = [(a["name"], a["required"], a["variadic"]) for a in bp["arguments"]]
    cpos = [(a["name"], a["required"], a["variadic"]) for a in cp["arguments"]]

    def show(pos):
        return " ".join(("<%s>" if r else "[%s]") % n + ("..." if v else "") for n, r, v in pos) or "(none)"
    if bpos != cpos:
        out.append(finding(REG, "help", subject, "positional arguments changed: %s -> %s" % (show(bpos), show(cpos))))
    bargs = {a["name"]: a for a in bp["arguments"]}
    for a in cp["arguments"]:
        o = bargs.get(a["name"])
        if o:
            out.extend(_compare_values(subject, "<%s>" % a["name"], o, a))
    for key in sorted(set(bp["options"]) - set(cp["options"])):
        out.append(finding(REG, "help", subject, "option `%s` removed" % key))
    for key in sorted(set(cp["options"]) - set(bp["options"])):
        o = cp["options"][key]
        out.append(finding(REG if o.get("required") else REV, "help", subject,
                           "new %soption `%s`%s" % ("required " if o.get("required") else "", key,
                                                    " " + o["value"] if o.get("value") else "")))
    for key in sorted(set(bp["options"]) & set(cp["options"])):
        o, n = bp["options"][key], cp["options"][key]
        if o.get("value") != n.get("value"):
            sev = REG if (o.get("value") is None) != (n.get("value") is None) else REV
            out.append(finding(sev, "help", subject, "option `%s` value %s -> %s" % (key, o.get("value"), n.get("value"))))
        if o.get("short") != n.get("short"):
            out.append(finding(REG if o.get("short") else REV, "help", subject,
                               "option `%s` short flag %s -> %s" % (key, o.get("short"), n.get("short"))))
        if not o.get("required") and n.get("required"):
            out.append(finding(REG, "help", subject, "option `%s` is now required" % key))
        out.extend(_compare_values(subject, "`%s`" % key, o, n))
    if len(out) == before and bp["usage"] != cp["usage"]:
        out.append(finding(REV, "help", subject, "usage changed: %r -> %r" % (bp["usage"], cp["usage"])))
    for name in sorted(set(bcmds) & set(ccmds)):
        out.extend(_compare_page(binname, (bpath + " " + name).strip(), (cpath + " " + name).strip(), btree, ctree))
    for g, n in pairs:
        out.extend(_compare_page(binname, (bpath + " " + g).strip(), (cpath + " " + n).strip(), btree, ctree))
    return out


def _compare_values(subject, what, o, n):
    out = []
    if o.get("default") != n.get("default"):
        out.append(finding(REG, "help", subject, "default of %s changed: %s -> %s" % (what, o.get("default"), n.get("default"))))
    op, np_ = set(o.get("possible") or []), set(n.get("possible") or [])
    if o.get("possible") is not None or n.get("possible") is not None:
        for v in sorted(op - np_):
            out.append(finding(REG, "help", subject, "%s no longer accepts %r" % (what, v)))
        for v in sorted(np_ - op):
            out.append(finding(REV, "help", subject, "%s now accepts %r" % (what, v)))
    if o.get("about") != n.get("about") and o.get("about") is not None and n.get("about") is not None \
            and what.startswith("`"):
        out.append(finding(REV, "help", subject, "help of %s changed: %r -> %r" % (what, o["about"], n["about"])))
    return out


def dedupe_across_bins(found):
    """The client tree is shared, so one change shows up under both binaries."""
    seen, out = {}, []
    for f in found:
        bin_, _, rest = f["subject"].partition(" ")
        key = (f["sev"], f["area"], rest, f["msg"])
        if key in seen and bin_ not in seen[key]["bins"]:
            seen[key]["bins"].append(bin_)
            continue
        f = dict(f, bins=[bin_])
        seen[key] = f
        out.append(f)
    for f in out:
        bins = f.pop("bins")
        if len(bins) > 1:
            f["subject"] = "%s %s" % ("+".join(sorted(bins)), f["subject"].partition(" ")[2])
    return out


CLIENT_ROOTS = ("status", "query", "execute", "subscribe", "service")


def help_parity(trees):
    """rift-cli is a second entry point into the same tree; any page that
    differs from rift's is a regression, whatever the baseline says."""
    out = []
    rift, cli = trees.get("rift") or {}, trees.get("rift-cli") or {}
    if not rift or not cli:
        return [finding(REG, "parity", "help", "one of the binaries has no help tree")]
    for path in sorted(set(rift) | set(cli)):
        if not path or path.split(" ")[0] not in CLIENT_ROOTS:
            continue
        a, b = rift.get(path), cli.get(path)
        if a is None or b is None:
            out.append(finding(REG, "parity", path, "only `%s` has this page" % ("rift" if b is None else "rift-cli")))
        elif a != b:
            keys = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
            out.append(finding(REG, "parity", path, "rift and rift-cli differ in %s" % ", ".join(keys)))
    top_r = set(rift.get("", {}).get("commands", {})) - {"sa"}
    top_c = set(cli.get("", {}).get("commands", {}))
    if top_r != top_c:
        out.append(finding(REG, "parity", "top level", "rift-cli commands %s != rift's minus `sa` %s"
                           % (sorted(top_c), sorted(top_r))))
    return out


def help_leaves(tree, root):
    return sorted(p for p, page in tree.items()
                  if p.split(" ")[0] == root and not [c for c in page["commands"] if c != "help"])


# ============================================================ invalid input
#
# Every invocation here is rejected before rift is reached, or would be sent
# and is caught by the unregistered service name. Never a valid `service` or
# `sa` subcommand (those install, stop or kill things), never bare `rift`
# (that starts a second window manager), never `rift` with a top-level flag
# that parses (`--validate` nulls the session's window-management bridge).

BOTH, RIFT_ONLY, CLI_ONLY = "both", "rift", "rift-cli"


def _static_cases():
    e = ["execute"]
    cases = [
        ("top: no subcommand", [], CLI_ONLY),
        ("top: unknown flag", ["--no-such-flag"], BOTH),
        ("top: unknown subcommand", ["no-such-command"], BOTH),
        ("top: query form without `query`", ["displays"], BOTH),
        ("top: `config` one-shot", ["config", "get"], BOTH),
        ("top: reactor-command one-shot", ["window", "next"], BOTH),
        # Not upstream's `settings`: once it exists it opens a window, so it
        # is left to the help tree to report.
        ("top: `sa` on rift-cli", ["sa", "status"], CLI_ONLY),
        ("top: --version", ["--version"], BOTH),
        ("top: -V", ["-V"], BOTH),
        ("service: missing subcommand", ["service"], BOTH),
        ("service: unknown subcommand", ["service", "no-such"], BOTH),
        ("sa: missing subcommand", ["sa"], RIFT_ONLY),
        ("sa: unknown subcommand", ["sa", "no-such"], RIFT_ONLY),
        ("status: unknown flag", ["status", "--no-such"], BOTH),
        ("status: extra argument", ["status", "extra"], BOTH),
        ("query: missing subcommand", ["query"], BOTH),
        ("query: unknown subcommand", ["query", "no-such"], BOTH),
        ("query workspaces: --space-id not a number", ["query", "workspaces", "--space-id", "abc"], BOTH),
        ("query workspaces: --display (upstream flag)", ["query", "workspaces", "--display", "X"], BOTH),
        ("query windows: --space-id not a number", ["query", "windows", "--space-id", "abc"], BOTH),
        ("query windows: --space-id negative", ["query", "windows", "--space-id", "-1"], BOTH),
        ("query windows: --display (upstream flag)", ["query", "windows", "--display", "X"], BOTH),
        ("query displays: extra argument", ["query", "displays", "extra"], BOTH),
        ("query window: missing id", ["query", "window"], BOTH),
        ("query window: bad JSON", ["query", "window", "{bad"], BOTH),
        ("query window: idx zero", ["query", "window", '{"pid":1,"idx":0}'], BOTH),
        ("query window: no pid", ["query", "window", '{"idx":5}'], BOTH),
        ("query window: debug-text form", ["query", "window", "WindowId { pid: 1, idx: 2 }"], BOTH),
        ("query applications: extra argument", ["query", "applications", "extra"], BOTH),
        ("query layout: --space-id not a number", ["query", "layout", "--space-id", "abc"], BOTH),
        ("query layout: --workspace-id negative", ["query", "layout", "--workspace-id", "-3"], BOTH),
        ("query layout: --display (upstream flag)", ["query", "layout", "--display", "X"], BOTH),
        ("query workspace-layout: --workspace-id not a number",
         ["query", "workspace-layout", "--workspace-id", "abc"], BOTH),
        ("query metrics: extra argument", ["query", "metrics", "extra"], BOTH),
        ("query binding-mode (upstream subcommand)", ["query", "binding-mode"], BOTH),
        ("execute: missing subcommand", e, BOTH),
        ("execute: unknown subcommand", e + ["no-such"], BOTH),
        ("execute binding-mode (upstream subcommand)", e + ["binding-mode", "default"], BOTH),
        ("execute window: missing subcommand", e + ["window"], BOTH),
        ("execute window focus: nothing", e + ["window", "focus"], BOTH),
        ("execute window focus: bad direction", e + ["window", "focus", "sideways"], BOTH),
        ("execute window focus: --window-server-id alone", e + ["window", "focus", "--window-server-id", "5"], BOTH),
        ("execute window focus: --window-id bad JSON", e + ["window", "focus", "--window-id", "{bad"], BOTH),
        ("execute window focus: direction and --window-id",
         e + ["window", "focus", "left", "--window-id", '{"pid":1,"idx":1}'], BOTH),
        ("execute window focus: bad --window-server-id",
         e + ["window", "focus", "--window-id", '{"pid":1,"idx":1}', "--window-server-id", "zz"], BOTH),
        ("execute window resize-grow: bad orientation", e + ["window", "resize-grow", "--orientation", "diagonal"], BOTH),
        ("execute window resize-shrink: bad orientation",
         e + ["window", "resize-shrink", "--orientation", "diagonal"], BOTH),
        ("execute window resize-by: missing amount", e + ["window", "resize-by"], BOTH),
        ("execute window resize-by: not a number", e + ["window", "resize-by", "abc"], BOTH),
        ("execute window resize-by: --amount as its help shows", e + ["window", "resize-by", "--amount", "0.05"], BOTH),
        ("execute window close: bad id", e + ["window", "close", "--window-id", "zz"], BOTH),
        ("execute window close: empty id", e + ["window", "close", "--window-id", ""], BOTH),
        ("execute window close: bad hex id", e + ["window", "close", "--window-id", "0xZZ"], BOTH),
        ("execute workspace: missing subcommand", e + ["workspace"], BOTH),
        ("execute workspace next: not a bool", e + ["workspace", "next", "maybe"], BOTH),
        ("execute workspace prev: not a bool", e + ["workspace", "prev", "maybe"], BOTH),
        ("execute workspace switch: missing index", e + ["workspace", "switch"], BOTH),
        ("execute workspace switch: not a number", e + ["workspace", "switch", "abc"], BOTH),
        ("execute workspace switch: negative", e + ["workspace", "switch", "-1"], BOTH),
        ("execute workspace switch: unknown index", e + ["workspace", "switch", "999"], BOTH),
        ("execute workspace move-window: missing index", e + ["workspace", "move-window"], BOTH),
        ("execute workspace move-window: not a number", e + ["workspace", "move-window", "abc"], BOTH),
        ("execute workspace move-window: bad window id", e + ["workspace", "move-window", "1", "abc"], BOTH),
        ("execute workspace toggle-layout: no modes", e + ["workspace", "toggle-layout"], BOTH),
        ("execute workspace toggle-layout: unknown mode", e + ["workspace", "toggle-layout", "bsp", "nonsense"], BOTH),
        ("execute workspace toggle-layout: floating", e + ["workspace", "toggle-layout", "bsp", "floating"], BOTH),
        ("execute workspace set-layout: missing mode", e + ["workspace", "set-layout"], BOTH),
        ("execute workspace set-layout: unknown mode", e + ["workspace", "set-layout", "nonsense"], BOTH),
        ("execute workspace set-layout: floating", e + ["workspace", "set-layout", "floating"], BOTH),
        ("execute workspace set-layout: --workspace-id not a number",
         e + ["workspace", "set-layout", "--workspace-id", "abc", "bsp"], BOTH),
        ("execute layout: missing subcommand", e + ["layout"], BOTH),
        ("execute layout move-node: missing direction", e + ["layout", "move-node"], BOTH),
        ("execute layout move-node: bad direction", e + ["layout", "move-node", "sideways"], BOTH),
        ("execute layout join-window: bad direction", e + ["layout", "join-window", "sideways"], BOTH),
        ("execute layout consume-or-expel-window: bad direction",
         e + ["layout", "consume-or-expel-window", "sideways"], BOTH),
        ("execute layout rotate: missing degrees", e + ["layout", "rotate"], BOTH),
        ("execute layout rotate: 45", e + ["layout", "rotate", "45"], BOTH),
        ("execute layout mirror: missing axis", e + ["layout", "mirror"], BOTH),
        ("execute layout mirror: z", e + ["layout", "mirror", "z"], BOTH),
        ("execute layout adjust-master-ratio: not a number", e + ["layout", "adjust-master-ratio", "abc"], BOTH),
        ("execute layout adjust-master-count: not an integer", e + ["layout", "adjust-master-count", "1.5"], BOTH),
        ("execute layout swap-windows: one id", e + ["layout", "swap-windows", '{"pid":1,"idx":1}'], BOTH),
        ("execute layout swap-windows: bad JSON", e + ["layout", "swap-windows", "{bad", '{"pid":1,"idx":1}'], BOTH),
        ("execute layout scroll-strip: not a number", e + ["layout", "scroll-strip", "abc"], BOTH),
        # clap reads a leading minus as a flag; only `-- -0.1` gets a
        # negative value through, which no help page says.
        ("execute layout scroll-strip: negative without --", e + ["layout", "scroll-strip", "-0.3"], BOTH),
        ("execute layout adjust-master-ratio: negative without --",
         e + ["layout", "adjust-master-ratio", "-0.1"], BOTH),
        ("execute layout adjust-master-count: negative without --",
         e + ["layout", "adjust-master-count", "-1"], BOTH),
        ("execute window resize-by: negative without --", e + ["window", "resize-by", "-0.05"], BOTH),
        ("execute layout switch-preset-column-width (upstream subcommand)",
         e + ["layout", "switch-preset-column-width"], BOTH),
        ("execute config: missing subcommand", e + ["config"], BOTH),
        ("execute config set-animate: missing value", e + ["config", "set-animate"], BOTH),
        ("execute config set-animate: not a bool", e + ["config", "set-animate", "maybe"], BOTH),
        ("execute config set-animation-duration: not a number", e + ["config", "set-animation-duration", "abc"], BOTH),
        ("execute config set-animation-fps: not a number", e + ["config", "set-animation-fps", "abc"], BOTH),
        ("execute config set-animation-easing: unknown easing", e + ["config", "set-animation-easing", "bouncy"], BOTH),
        ("execute config set-mouse-follows-focus: not a bool", e + ["config", "set-mouse-follows-focus", "maybe"], BOTH),
        # A `bool` positional is a clap flag in this build: no value at all is
        # accepted, so the subcommand can only ever turn the setting on.
        ("execute config set-mouse-follows-focus: explicit false",
         e + ["config", "set-mouse-follows-focus", "false"], BOTH),
        ("execute config set-mouse-follows-focus: no value", e + ["config", "set-mouse-follows-focus"], BOTH),
        ("execute config set-focus-follows-mouse: explicit true",
         e + ["config", "set-focus-follows-mouse", "true"], BOTH),
        ("execute config set-mouse-hides-on-focus: not a bool", e + ["config", "set-mouse-hides-on-focus", "maybe"], BOTH),
        ("execute config set-focus-follows-mouse: not a bool", e + ["config", "set-focus-follows-mouse", "maybe"], BOTH),
        ("execute config set-stack-offset: not a number", e + ["config", "set-stack-offset", "abc"], BOTH),
        ("execute config set-stack-default-orientation: unknown value",
         e + ["config", "set-stack-default-orientation", "diagonal"], BOTH),
        ("execute config set-outer-gaps: three values", e + ["config", "set-outer-gaps", "1", "2", "3"], BOTH),
        ("execute config set-outer-gaps: negative", e + ["config", "set-outer-gaps", "-1", "0", "0", "0"], BOTH),
        ("execute config set-inner-gaps: one value", e + ["config", "set-inner-gaps", "1"], BOTH),
        ("execute config set: missing value", e + ["config", "set", "settings.animate"], BOTH),
        ("execute mission-control: missing subcommand", e + ["mission-control"], BOTH),
        ("execute display: missing subcommand", e + ["display"], BOTH),
        ("execute display focus: no selector", e + ["display", "focus"], BOTH),
        ("execute display focus: bad direction", e + ["display", "focus", "--direction", "sideways"], BOTH),
        ("execute display focus: two selectors", e + ["display", "focus", "--index", "0", "--uuid", "X"], BOTH),
        ("execute display focus: --index not a number", e + ["display", "focus", "--index", "abc"], BOTH),
        ("execute display move-mouse-to-index: missing index", e + ["display", "move-mouse-to-index"], BOTH),
        ("execute display move-mouse-to-index: not a number", e + ["display", "move-mouse-to-index", "abc"], BOTH),
        ("execute display move-mouse-to-uuid: missing uuid", e + ["display", "move-mouse-to-uuid"], BOTH),
        ("execute display move-window: no selector", e + ["display", "move-window"], BOTH),
        ("execute display move-window: bad window id",
         e + ["display", "move-window", "--index", "0", "--window-id", "abc"], BOTH),
        ("execute space: missing subcommand", e + ["space"], BOTH),
        ("execute space switch-to: zero", e + ["space", "switch-to", "0"], BOTH),
        ("execute space switch-to: missing index", e + ["space", "switch-to"], BOTH),
        ("execute space switch-to: not a number", e + ["space", "switch-to", "abc"], BOTH),
        ("execute space move-window: zero", e + ["space", "move-window", "0"], BOTH),
        ("execute space move-window: missing index", e + ["space", "move-window"], BOTH),
        ("execute space switch: bad direction", e + ["space", "switch", "sideways"], BOTH),
        ("execute space switch: missing direction", e + ["space", "switch"], BOTH),
        ("execute save-layout: neither PATH nor --master", e + ["save-layout"], BOTH),
        ("execute save-layout: both PATH and --master", e + ["save-layout", "--master", GOUT + "/x.ron"], BOTH),
        ("execute load-layout: neither PATH nor --master", e + ["load-layout"], BOTH),
        ("execute load-layout: missing file", e + ["load-layout", GOUT + "/does-not-exist.ron"], BOTH),
        ("execute load-layout: not a layout file", e + ["load-layout", GOUT + "/garbage.ron"], BOTH),
        ("execute load-layout: unknown scope", e + ["load-layout", "--master", "--scope", "everywhere"], BOTH),
        ("execute load-layout: --scope displays (upstream value)",
         e + ["load-layout", "--master", "--scope", "displays"], BOTH),
        ("execute trace: missing subcommand", e + ["trace"], BOTH),
        ("execute trace start: missing path", e + ["trace", "start"], BOTH),
        ("execute trace dump: missing path", e + ["trace", "dump"], BOTH),
        ("subscribe: missing subcommand", ["subscribe"], BOTH),
        ("subscribe mach: missing event", ["subscribe", "mach"], BOTH),
        ("subscribe mach: unknown event", ["subscribe", "mach", "no_such_event"], BOTH),
        ("subscribe cli: unknown event",
         ["subscribe", "cli", "--event", "no_such_event", "--command", "/usr/bin/true"], BOTH),
        ("subscribe cli: missing --command", ["subscribe", "cli", "--event", "*"], BOTH),
        ("subscribe unsub-mach: unknown event", ["subscribe", "unsub-mach", "no_such_event"], BOTH),
        ("subscribe unsub-cli: unknown event", ["subscribe", "unsub-cli", "no_such_event"], BOTH),
    ]
    # Every leaf that takes nothing, given something: clap's own rejection.
    for path in (["status"], ["query", "displays"],
                 ["execute", "window", "next"], ["execute", "window", "prev"],
                 ["execute", "window", "toggle-float"], ["execute", "window", "toggle-fullscreen"],
                 ["execute", "window", "toggle-fullscreen-within-gaps"],
                 ["execute", "workspace", "create"], ["execute", "workspace", "destroy"],
                 ["execute", "workspace", "last"],
                 ["execute", "layout", "ascend"], ["execute", "layout", "descend"],
                 ["execute", "layout", "toggle-stack"], ["execute", "layout", "toggle-orientation"],
                 ["execute", "layout", "unjoin"], ["execute", "layout", "balance"],
                 ["execute", "layout", "next-window"], ["execute", "layout", "prev-window"],
                 ["execute", "layout", "toggle-focus-float"], ["execute", "layout", "promote-to-master"],
                 ["execute", "layout", "swap-master-stack"], ["execute", "layout", "snap-strip"],
                 ["execute", "layout", "center-selection"],
                 ["execute", "config", "get"], ["execute", "config", "save"], ["execute", "config", "reload"],
                 ["execute", "mission-control", "show-all"], ["execute", "mission-control", "show-current"],
                 ["execute", "mission-control", "dismiss"],
                 ["execute", "space", "toggle-activated"], ["execute", "space", "create"],
                 ["execute", "space", "destroy"], ["execute", "space", "restore-departure"],
                 ["execute", "save-and-exit"], ["execute", "debug"], ["execute", "serialize"],
                 ["execute", "toggle-space-activated"], ["execute", "show-timing"],
                 ["execute", "trace", "stop"], ["subscribe", "list-cli"]):
        cases.append(("%s: extra argument" % " ".join(path), path + ["extra"], BOTH))
    return cases


STATIC_CASES = _static_cases()

# Read-only, so these go to the real rift. Not `query workspaces --space-id`
# or `query workspace-layout --space-id` with an id no desktop has: both create
# a workspace for it (see the exercise's server-side cases).
LIVE_CASES = [
    ("query window: unknown id", ["query", "window", '{"pid":1,"idx":999999}']),
    ("query window: unknown id, debug-text form", ["query", "window", "WindowId { pid: 1, idx: 999999 }"]),
    ("query layout: unknown workspace index", ["query", "layout", "--workspace-id", "999"]),
    ("query layout: unknown space id", ["query", "layout", "--space-id", "999999999"]),
    ("query windows: unknown space id", ["query", "windows", "--space-id", "999999999"]),
    ("query workspace-layout: unknown workspace index", ["query", "workspace-layout", "--workspace-id", "999"]),
]


def classify(rc, out, err):
    """How far an invocation got: the parser, the client's own checks, a
    panic, or all the way to the IPC send."""
    text = err or ""
    if rc == 0:
        return "accepted"
    if "panicked at" in text:
        return "panic"
    if "service is not registered" in text:
        return "sent"
    if rc == 2:
        return "parse"  # clap: a usage error, or the help page for a missing subcommand
    if text.lstrip().startswith("{"):
        return "server"
    if rc == 1:
        return "client"
    return "other"


def run_bin(binname, args, env_extra=None, timeout=25, retry=False):
    """One invocation. `retry` is for the read-only probes, which run while
    other harnesses may be restarting the guest's rift: a client that found
    no service at all is asked again, a moment later, before its answer
    counts."""
    env = dict(os.environ)
    env.pop("RIFT_CLI_PRETTY", None)
    env.update(env_extra or {})
    for attempt in range(4 if retry else 1):
        try:
            p = subprocess.run([os.path.join(GBIN, binname)] + list(args), capture_output=True, text=True,
                               timeout=timeout, env=env, stdin=subprocess.DEVNULL)
            rc, out, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            rc, out, err = 124, "", "timed out after %ss" % timeout
        if not (retry and rc != 0 and "service is not registered" in err):
            break
        time.sleep(2.0)
    return rc, out, err


def run_cases(cases, bogus):
    out = {}
    for case in cases:
        cid, args = case[0], case[1]
        bins = case[2] if len(case) > 2 else BOTH
        entry = {"argv": args}
        for binname in ("rift", "rift-cli"):
            if bins not in (BOTH, binname):
                continue
            rc, so, se = run_bin(binname, args, {"RIFT_BS_NAME": BOGUS_SERVICE} if bogus else None,
                                 retry=not bogus)
            r = {"exit": rc, "stage": classify(rc, so, se), "stderr": describe_stderr(se)}
            if rc == 0 or not bogus:
                r["stdout"] = describe_stdout(so)
            entry[binname] = r
        out[cid] = entry
    return out


def describe_stdout(out, form=None, volatile=None):
    text = (out or "").strip()
    if not text:
        return {"empty": True}
    try:
        v = json.loads(text)
    except ValueError:
        first = text.splitlines()[0]
        first = re.sub(r"\b\d+\.\d+\.\d+(-[\w.]+)?(\+[\w.]+)?\b", "<VERSION>", first)
        return {"text": norm_text(first, volatile)}
    if isinstance(v, str):
        return {"literal": norm_text(v, volatile)}
    return {"shape": form_shape(form, [v])}


def compare_argv(area, base, cur):
    out = []
    for cid in sorted(set(base) | set(cur)):
        b, c = base.get(cid), cur.get(cid)
        if b is None:
            continue  # the case list grew; nothing to compare it with
        if c is None:
            out.append(finding(REV, area, cid, "case not run this time"))
            continue
        for binname in ("rift", "rift-cli"):
            ob, oc = b.get(binname), c.get(binname)
            if ob is None or oc is None:
                continue
            subject = "%s: %s" % (binname, " ".join(b["argv"]) or "(no arguments)")
            out.extend(_compare_invocation(area, subject, cid, ob, oc))
    return dedupe_across_bins(out)


def _said(r):
    s = r.get("stderr") or {}
    return s.get("message") or s.get("first") or s.get("panic") or ""


def _compare_invocation(area, subject, cid, ob, oc):
    out = []
    if ob["exit"] != oc["exit"] or ob["stage"] != oc["stage"]:
        sev = REG
        if ob["stage"] == "panic" and oc["stage"] != "panic":
            sev = REV  # it stopped panicking
        elif ob["stage"] == "parse" and oc["stage"] in ("sent", "accepted", "server"):
            sev = REV  # the parser accepts something new (a flag upstream added)
        out.append(finding(sev, area, subject, "[%s] exit %s/%s -> %s/%s (was: %r; now: %r)"
                           % (cid, ob["exit"], ob["stage"], oc["exit"], oc["stage"], _said(ob), _said(oc))))
    elif _said(ob) != _said(oc):
        out.append(finding(REV, area, subject, "[%s] message changed: %r -> %r" % (cid, _said(ob), _said(oc))))
    if "stdout" in ob and "stdout" in oc and ob["exit"] == oc["exit"]:
        bs, cs = ob["stdout"], oc["stdout"]
        if "shape" in bs and "shape" in cs:
            out.extend(compare_shapes(area, subject, bs["shape"], cs["shape"]))
        elif bs != cs:
            out.append(finding(REG if "literal" in bs else REV, area, subject,
                               "[%s] stdout %s -> %s" % (cid, json.dumps(bs), json.dumps(cs))))
    return out


def argv_parity(cases):
    out = []
    for cid, entry in sorted(cases.items()):
        a, b = entry.get("rift"), entry.get("rift-cli")
        if a is None or b is None:
            continue
        if (a["exit"], a["stage"], _said(a)) != (b["exit"], b["stage"], _said(b)):
            if cid.startswith("top:"):
                continue  # the two top levels differ by design
            out.append(finding(REG, "parity", cid, "rift exits %s/%s %r, rift-cli %s/%s %r"
                               % (a["exit"], a["stage"], _said(a), b["exit"], b["stage"], _said(b))))
    return out


# ====================================================== guest: read-only side

def query_json(args, binname="rift-cli"):
    rc, out, _ = run_bin(binname, args, retry=True)
    if rc != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def guest_meta():
    meta = {}
    for binname in ("rift", "rift-cli"):
        rc, out, _ = run_bin(binname, ["--version"])
        meta[binname.replace("-", "_") + "_version"] = out.strip()
    metrics = query_json(["query", "metrics"]) or {}
    meta["running_version"] = metrics.get("version") if isinstance(metrics, dict) else None
    displays = query_json(["query", "displays"]) or []
    meta["display_count"] = len(displays)
    meta["displays"] = sorted([int(round(d["frame"]["size"]["width"])), int(round(d["frame"]["size"]["height"]))]
                              for d in displays if isinstance(d, dict) and d.get("frame"))
    for key, flag in (("macos", "-productVersion"), ("macos_build", "-buildVersion")):
        try:
            meta[key] = subprocess.run(["sw_vers", flag], capture_output=True, text=True).stdout.strip()
        except OSError:
            meta[key] = None
    return meta


def collect_help():
    trees = {}
    for binname in ("rift", "rift-cli"):
        pages, queue = {}, [[]]
        while queue:
            path = queue.pop(0)
            rc, out, err = run_bin(binname, path + ["-h"])
            page = parse_help(out if out.strip() else err)
            page["exit"] = rc
            pages[" ".join(path)] = page
            for name in page["commands"]:
                if name != "help":
                    queue.append(path + [name])
        trees[binname] = pages
    return trees


def version_formats():
    out = {}
    for binname in ("rift", "rift-cli"):
        rc, so, _ = run_bin(binname, ["--version"])
        m = re.match(r"^(\S+) (\S+)$", so.strip())
        out[binname] = {"exit": rc, "format": "%s <VERSION>" % m.group(1) if m else norm_text(so)}
    return out


def tty_checks():
    """rift-cli announces its deprecation on a terminal and nowhere else:
    rift runs these strings from hotkeys and subscriptions, where a line on
    every stderr would land in logs and in anything parsing them."""
    import pty
    out = {}
    for binname in ("rift", "rift-cli"):
        # The slave stays open until the output is read: on macOS closing the
        # last slave descriptor discards whatever the master had not read.
        master, slave = pty.openpty()
        subprocess.run([os.path.join(GBIN, binname), "--version"], stdout=subprocess.DEVNULL,
                       stderr=slave, stdin=subprocess.DEVNULL, timeout=20)
        data = b""
        while True:
            ready, _, _ = select.select([master], [], [], 0.3)
            if not ready:
                break
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        os.close(slave)
        os.close(master)
        _, _, quiet = run_bin(binname, ["--version"])
        out[binname] = {"announces_deprecation_on_tty": b"deprecated" in data,
                        "stderr_silent_off_tty": not quiet.strip()}
    return out


def static_queries():
    """Every query form against whatever the guest holds right now.

    Only desktops some display is showing: asking `query workspaces` or
    `query workspace-layout` about any other desktop makes rift create its
    workspaces on the spot, which is not a read.
    """
    displays = query_json(["query", "displays"]) or []
    shown = [str(d["space"]) for d in displays if isinstance(d, dict) and d.get("space") is not None]
    listed = []
    for s in shown:
        listed.extend(query_json(["query", "windows", "--space-id", s]) or [])
    probes = [
        ("query displays", "query displays", [["query", "displays"]]),
        ("query windows", "query windows", [["query", "windows"]]),
        ("query windows --space-id <shown>", "query windows", [["query", "windows", "--space-id", s] for s in shown]),
        ("query window <listed>", "query window",
         [["query", "window", json.dumps(w["id"])] for w in listed[:3] if isinstance(w.get("id"), dict)]),
        ("query workspaces", "query workspaces", [["query", "workspaces"]]),
        ("query workspaces --space-id <shown>", "query workspaces",
         [["query", "workspaces", "--space-id", s] for s in shown]),
        ("query workspace-layout", "query workspace-layout", [["query", "workspace-layout"]]),
        ("query workspace-layout --space-id <shown>", "query workspace-layout",
         [["query", "workspace-layout", "--space-id", s] for s in shown]),
        ("query workspace-layout --workspace-id 0", "query workspace-layout",
         [["query", "workspace-layout", "--workspace-id", "0"]]),
        ("query layout", "query layout", [["query", "layout"]]),
        ("query layout --space-id <shown>", "query layout", [["query", "layout", "--space-id", s] for s in shown]),
        ("query layout --workspace-id 0", "query layout", [["query", "layout", "--workspace-id", "0"]]),
        ("query layout --space-id <shown> --workspace-id 0", "query layout",
         [["query", "layout", "--space-id", s, "--workspace-id", "0"] for s in shown]),
        ("query applications", "query applications", [["query", "applications"]]),
        ("query metrics", "query metrics", [["query", "metrics"]]),
        ("status --json", "status", [["status", "--json"]]),
        ("execute config get", "config get", [["execute", "config", "get"]]),
        ("subscribe list-cli", "subscribe list-cli", [["subscribe", "list-cli"]]),
    ]
    out = {}
    for name, form, invocations in probes:
        if not invocations:
            out[name] = {"form": form, "skipped": "nothing to ask about in the guest right now"}
            continue
        exits, samples = set(), []
        for args in invocations:
            rc, so, _ = run_bin("rift-cli", args, retry=True)
            exits.add(rc)
            try:
                samples.append(json.loads(so))
            except ValueError:
                pass
        out[name] = {"form": form, "exits": sorted(exits), "shape": form_shape(form, samples)}
    # The text report is for people; what a script can lean on is its rows.
    rc, so, _ = run_bin("rift-cli", ["status"], retry=True)
    report = query_json(["status", "--json"]) or {}
    names = [c.get("name") for c in report.get("checks", [])] if isinstance(report, dict) else []
    out["status"] = {"form": "status text", "exits": [rc],
                     "rows": sorted(n for n in names if any(line.startswith(n) for line in so.splitlines()))}
    return out


def collect_all():
    os.makedirs(GOUT, exist_ok=True)
    with open(os.path.join(GOUT, "garbage.ron"), "w") as fh:
        fh.write("this is not a layout file\n")
    return {
        "meta": guest_meta(),
        "help": collect_help(),
        "versions": version_formats(),
        "tty": tty_checks(),
        "argv": run_cases(STATIC_CASES, bogus=True),
        "argv_live": run_cases(LIVE_CASES, bogus=False),
        "queries": static_queries(),
    }


def guest_collect():
    sys.stdout.write(json.dumps(collect_all(), sort_keys=True))
    return 0


# ======================================================= guest: the exercise

DOCS = os.path.join(GOUT, "docs")
N_TILED = 5


def wkey(wid):
    return (wid.get("pid"), wid.get("idx")) if isinstance(wid, dict) else None


def wjson(key):
    return json.dumps({"pid": key[0], "idx": key[1]})


def tree_nodes(lay):
    out = []

    def walk(n, depth):
        out.append((depth, n))
        for c in n.get("children") or []:
            walk(c, depth + 1)
    if isinstance(lay, dict) and isinstance(lay.get("container_tree"), dict):
        walk(lay["container_tree"], 0)
    return out


def leaves(lay):
    return [wkey(n["window_id"]) for _, n in tree_nodes(lay) if n.get("window_id")]


def sig_struct(lay):
    return tuple((d, n.get("node_type"), n.get("layout_kind"), wkey(n.get("window_id"))) for d, n in tree_nodes(lay))


def sig_weights(lay):
    return tuple(round(n.get("weight") or 0.0, 3) for _, n in tree_nodes(lay))


def sig_kinds(lay):
    return tuple(n.get("layout_kind") for _, n in tree_nodes(lay) if n.get("node_type") == "container")


def sig_frames(lay):
    def r(f):
        o, s = f.get("origin", {}), f.get("size", {})
        return (round(o.get("x", 0)), round(o.get("y", 0)), round(s.get("width", 0)), round(s.get("height", 0)))
    return tuple((wkey(n.get("window_id")), r(n.get("frame") or {})) for _, n in tree_nodes(lay) if n.get("window_id"))


def sig_selected(lay):
    return tuple((i, n.get("node_type")) for i, (_, n) in enumerate(tree_nodes(lay)) if n.get("is_selected"))


def floating(lay):
    return {wkey(w) for w in (lay or {}).get("floating_windows") or []}


def focused(lay):
    return wkey((lay or {}).get("focused_window"))


def fullscreen_of(lay, key):
    for _, n in tree_nodes(lay):
        if wkey(n.get("window_id")) == key:
            return bool(n.get("is_fullscreen")), bool(n.get("is_fullscreen_within_gaps"))
    return None


def masters(lay):
    out = []

    def walk(n, inside):
        here = inside or n.get("role") == "master"
        if n.get("window_id") and here:
            out.append(wkey(n["window_id"]))
        for c in n.get("children") or []:
            walk(c, here)
    if isinstance(lay, dict) and isinstance(lay.get("container_tree"), dict):
        walk(lay["container_tree"], False)
    return out


def balanced(lay):
    for _, n in tree_nodes(lay):
        ws = [c.get("weight") for c in n.get("children") or [] if c.get("weight") is not None]
        if len(ws) > 1 and max(ws) - min(ws) > 0.02 * max(max(ws), 1e-9):
            return False
    return True


def leaf_frames(lay):
    out = {}
    for _, n in tree_nodes(lay):
        if n.get("window_id"):
            f = n.get("frame") or {}
            o, sz = f.get("origin", {}), f.get("size", {})
            out[wkey(n["window_id"])] = (o.get("x", 0), o.get("y", 0), sz.get("width", 0), sz.get("height", 0))
    return out


def neighbour_direction(lay, key):
    """A direction in which the tree has another window beside `key`.

    The trees the exercise builds are whatever bsp makes of five windows,
    and a window spanning the display has no neighbour across it: a move or
    a focus that way is correctly a no-op, and testing it says nothing.
    """
    frames = leaf_frames(lay)
    if key not in frames:
        return "right"
    x, y, w, h = frames[key]
    for d in ("right", "down", "left", "up"):
        for k, (gx, gy, gw, gh) in frames.items():
            if k == key:
                continue
            across = gy < y + h - 1 and gy + gh > y + 1
            along = gx < x + w - 1 and gx + gw > x + 1
            if (d == "right" and across and gx >= x + w - 2) or (d == "left" and across and gx + gw <= x + 2) \
                    or (d == "down" and along and gy >= y + h - 2) or (d == "up" and along and gy + gh <= y + 2):
                return d
    return "right"


def leaves_under(lay, kind):
    """Windows with an ancestor split of this layout kind."""
    out = []

    def walk(n, inside):
        if n.get("window_id") and inside:
            out.append(wkey(n["window_id"]))
        here = inside or n.get("layout_kind") == kind
        for c in n.get("children") or []:
            walk(c, here)
    if isinstance(lay, dict) and isinstance(lay.get("container_tree"), dict):
        walk(lay["container_tree"], False)
    return out


def changed(fn):
    return lambda b, a: a is not None and fn(a) != fn(b)


def stacked(lay):
    return any(str(k).endswith("_stack") for k in sig_kinds(lay))


class EventTap:
    """A background `subscribe mach` whose output is read as it arrives."""

    def __init__(self, kind, path):
        self.path = path
        self.out = open(path, "w")
        self.err = open(path + ".err", "w")
        self.proc = subprocess.Popen([CLI, "subscribe", "mach", kind], stdout=self.out, stderr=self.err,
                                     stdin=subprocess.DEVNULL)
        self.reader = open(path, "r")
        self.buf = ""

    def read(self):
        chunk = self.reader.read()
        if not chunk:
            return []
        self.buf += chunk
        lines = self.buf.split("\n")
        self.buf = lines.pop()
        events = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
        return events

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for fh in (self.out, self.err, self.reader):
            try:
                fh.close()
            except OSError:
                pass
        with open(self.path + ".err") as fh:
            return fh.read().strip()


RECORDER = """#!/bin/sh
# cli-contract: what a `subscribe cli` command receives, one file per event.
f=$(mktemp "%s/ev.XXXXXX") || exit 0
{ env | grep '^RIFT_' | cut -d= -f1 | sort | tr '\\n' ' '; printf '\\n%%s\\n' "$1"; } > "$f"
"""

# Execute leaves the exercise deliberately does not run, and why. Anything in
# the help tree that is neither exercised nor listed here fails the baseline.
EXEMPT = {}


class Exercise:
    def __init__(self, token, only=None, debug=False):
        self.token = token
        self.debug = debug
        self.only = set(only or [])
        self.steps = {}
        self.samples = {}
        self.server = {}
        self.events = []          # (label, event)
        self.label = "(setup)"
        self.problems = []
        self.notes = []
        self.volatile = {}
        self.tap = self.tap_one = None
        self.S = None
        self.W = []
        self.F = None
        self.wsid = {}
        self.main = self.other = None
        self.found = None
        self.cli_sub_dir = os.path.join(GOUT, "clisub")
        self.rift_out = "/tmp/rift.out"
        self.made = None

    # ---------------------------------------------------------- primitives

    def cli(self, args, timeout=25):
        try:
            p = subprocess.run([CLI] + list(args), capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL)
            return p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            return 124, "", "timed out after %ss" % timeout

    def q(self, *args):
        rc, out, _ = self.cli(["query"] + list(args))
        if rc != 0:
            return None
        try:
            return json.loads(out)
        except ValueError:
            return None

    def config(self):
        rc, out, _ = self.cli(["execute", "config", "get"])
        try:
            return json.loads(out) if rc == 0 else None
        except ValueError:
            return None

    def lay(self, space=None):
        return self.q("layout", "--space-id", str(space if space is not None else self.S))

    def wins(self, space=None):
        return self.q("windows", "--space-id", str(space if space is not None else self.S)) or []

    def displays(self):
        return self.q("displays") or []

    def problem(self, msg):
        say("  PROBLEM: " + msg)
        self.problems.append(msg)

    def wait(self, pred, timeout=4.0, step=0.25):
        deadline = time.time() + timeout
        while True:
            try:
                if pred():
                    return True
            except Exception:
                pass
            if time.time() > deadline:
                return False
            time.sleep(step)

    def drain(self, quiet=0.0, cap=0.0):
        kinds = []
        if not self.tap:
            return kinds
        deadline = time.time() + cap
        last = time.time()
        while True:
            new = self.tap.read()
            for ev in new:
                self.events.append((self.label, ev))
                kinds.append(ev.get("type"))
            if new:
                last = time.time()
            if time.time() - last >= quiet or time.time() >= deadline:
                return kinds
            time.sleep(0.05)

    def vol(self, raw, placeholder, kind=None):
        """Register run-specific text. Ids that are bare numbers carry a
        `kind` and are replaced only where they cannot be anything else."""
        if raw is None or str(raw) == "":
            return
        self.volatile[("%s:%s" % (kind, raw)) if kind else str(raw)] = placeholder

    def norm_argv(self, args):
        out = []
        for i, a in enumerate(args):
            prev = args[i - 1] if i else ""
            if a in self.volatile:
                out.append(self.volatile[a])
            elif prev in ("--window-id", "--window-server-id") and ("wsid:" + a) in self.volatile:
                out.append(self.volatile["wsid:" + a])
            else:
                out.append(norm_text(a))
        return out

    def focus(self, key, quiet=False):
        """Focus a window and wait until rift says it is focused."""
        self.drain()
        self.label = "(helper)"
        args = ["execute", "window", "focus", "--window-id", wjson(key)]
        if self.wsid.get(key):
            args += ["--window-server-id", str(self.wsid[key])]
        space = self.space_of(key)
        ok = False
        # Twice if need be: a focus sent while the previous one is still
        # being raised can be dropped, and the step after it then acts on
        # whatever is focused instead (seen once on `workspace move-window`).
        for _ in range(2):
            self.cli(args)
            ok = self.wait(lambda: focused(self.lay(space)) == key, 3.0)
            if ok:
                break
        if not ok and not quiet:
            self.notes.append("focus on a test window did not land before a step")
        self.drain()
        return ok

    def space_of(self, key):
        for d in self.displays():
            s = d.get("space")
            if s is not None and any(wkey(w.get("id")) == key for w in self.wins(s)):
                return s
        return self.S

    def step(self, label, args, before=None, check=None, after=None, noop=None, timeout=4.0, form=None,
             expect_exit=0, cli_timeout=25, exits_rift=False):
        """Run one execute variant; record what it answered and what it did.

        `before()` reads the state the check compares; `check(b, a)` is polled
        against a fresh reading until it holds or `timeout` passes. `noop` is
        the documented reason a variant has nothing to observe here.
        """
        self.drain()
        self.label = label
        b = before() if before else None
        rc, out, err = self.cli(args, timeout=cli_timeout)
        effect = {}
        if noop:
            effect = {"observed": None, "noop": noop}
        elif check:
            read = after or before
            box = {}

            def holds():
                box["a"] = read() if read else None
                return check(b, box["a"])
            effect = {"observed": self.wait(holds, timeout)}
            if self.debug:
                self.dump(label, {"before": b, "after": box.get("a"), "stdout": out, "stderr": err,
                                  "where": self.debug_where()})
        kinds = self.drain(quiet=0.35, cap=2.5)
        rec = {"argv": self.norm_argv(args), "exit": rc, "success": rc == 0,
               "stdout": describe_stdout(out, form, self.volatile), "effect": effect,
               "events": sorted({k for k in kinds if k})}
        if err.strip():
            rec["stderr"] = describe_stderr(err, self.volatile)
        if rc != expect_exit:
            self.notes.append("%s exited %d where %d was expected" % (label, rc, expect_exit))
        if not exits_rift and not self.rift_alive():
            # A crash is the most important thing a step can do, and every
            # step after it would measure a guest with no rift: say so, bring
            # rift back the way the batteries do, and skip to the restore.
            rec["rift_died"] = True
            self.problem("rift died after `%s`; restarted it and skipped the rest of the run"
                         % " ".join(rec["argv"]))
            self.revive()
        self.steps[label] = rec
        shown = "noop" if noop else ("yes" if effect.get("observed") else ("NO" if check else "-"))
        say("  %-58s exit=%-3d effect=%s" % (label, rc, shown))
        self.label = "(between steps)"
        return rec

    def debug_where(self):
        """Which desktop each test window is on, and the window server's
        frames: what a failed check usually needs."""
        where = {}
        for d in self.displays():
            for x in (d.get("space_ids") or []):
                for w in self.wins(x):
                    if w.get("window_server_id") in set(self.wsid.values()):
                        where[str(w.get("window_server_id"))] = x
        try:
            frames = subprocess.run([os.path.join(GBIN, "dtool"), "frames"], capture_output=True, text=True,
                                    timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            frames = ""
        mine = {str(v) for v in self.wsid.values()}
        return {"spaces": where, "frames": [l for l in frames.splitlines() if l.split(" ")[0] in mine]}

    def dump(self, label, data):
        """Raw readings for a person debugging a check; never recorded."""
        d = os.path.join(GOUT, "raw")
        os.makedirs(d, exist_ok=True)
        name = "%03d-%s.json" % (len(self.steps), re.sub(r"[^A-Za-z0-9]+", "-", label).strip("-"))
        with open(os.path.join(d, name), "w") as fh:
            fh.write(json.dumps(data, sort_keys=True, indent=1, default=str))

    def rift_alive(self):
        return subprocess.run(["pgrep", "-x", "rift"], capture_output=True).returncode == 0

    def revive(self):
        import chaos
        self.dead = True
        self.stop_taps()
        chaos.restart_rift()

    def probe(self, name, form, args):
        rc, out, _ = self.cli(args)
        slot = self.samples.setdefault(name, {"form": form, "exits": set(), "values": []})
        slot["exits"].add(rc)
        try:
            slot["values"].append(json.loads(out))
        except ValueError:
            pass

    def anchor(self):
        """Keyboard focus on a tiled test window on the test desktop, before
        each phase: layout and workspace commands act on the desktop of the
        focused window, and one phase leaving focus elsewhere (on the other
        display, on a floating window) would aim every command of the next
        at the wrong desktop."""
        if self.main is None or self.S is None or getattr(self, "dead", False):
            return
        tiled = [k for k in leaves(self.lay()) if k in self.W]
        if not tiled:
            return
        if self.shown(self.main["uuid"]) != self.S:
            self.show_S()
        self.cli(["execute", "display", "focus", "--uuid", self.main["uuid"]])
        self.focus(tiled[0], quiet=True)

    def run_phase(self, name, fn, always=False):
        if self.only and name not in self.only and not always:
            return
        if getattr(self, "dead", False) and not always:
            say("-- %s (skipped: rift died earlier in the run)" % name)
            return
        say("-- %s" % name)
        try:
            fn()
        except Exception as exc:  # one phase failing must not skip the restore
            import traceback
            where = traceback.extract_tb(exc.__traceback__)[-2:]
            self.problem("phase %s raised %s: %s at %s" % (name, type(exc).__name__, exc,
                                                           " <- ".join("%s:%d" % (f.name, f.lineno) for f in where)))

    # ------------------------------------------------------------ the run

    def run(self):
        say("cli-contract exercise: %s" % run_bin("rift", ["--version"])[1].strip())
        if not self.preflight():
            return self.finish()
        ready = False
        try:
            try:
                self.start_taps()
                ready = self.setup_windows()
                if ready:
                    # Scrolling comes late: the window server can take one of
                    # its columns to the other display a beat after the phase
                    # ends, and every phase that commands the test desktop
                    # through focus would then command the other one.
                    for name, fn in (("probes", self.phase_probes), ("window", self.phase_window),
                                     ("bsp", self.phase_bsp), ("traditional", self.phase_traditional),
                                     ("stack", self.phase_stack), ("master_stack", self.phase_master),
                                     ("workspace", self.phase_workspace), ("config", self.phase_config),
                                     ("display", self.phase_display), ("space", self.phase_space),
                                     ("mission-control", self.phase_mission), ("layout-files", self.phase_files),
                                     ("trace", self.phase_trace), ("server-side", self.phase_server),
                                     ("scrolling", self.phase_scrolling), ("title", self.phase_title),
                                     ("subscribe", self.phase_subscribe), ("close", self.phase_close),
                                     ("output", self.phase_output)):
                        self.anchor()
                        self.run_phase(name, fn)
            finally:
                self.run_phase("restore", self.cleanup, always=True)
            if ready:
                # On the harness's own desktop once its windows are gone, so
                # deactivating a desktop untiles nothing of anyone's.
                self.run_phase("activation", self.phase_activation)
            self.run_phase("teardown", self.phase_teardown, always=True)
        finally:
            # A subscriber left running outlives this job (vm-exec abandons
            # the process group), so it is stopped on every path out.
            self.stop_taps()
        self.run_phase("displays", self.restore_displays, always=True)
        exiting = ready and (not self.only or "exit" in self.only)
        self.run_phase("verify", lambda: self.verify_restored(("state",) if exiting else ("state", "activation")),
                       always=True)
        if exiting:
            self.run_phase("exit", self.phase_exit)
            self.run_phase("verify after restart", lambda: self.verify_restored(("activation",)), always=True)
        return self.finish()

    def preflight(self):
        os.makedirs(GOUT, exist_ok=True)
        # Nothing from an earlier run may be read as this one's: a stale
        # recorder file would count as an event this build delivered.
        for d in (GOUT, DOCS, self.cli_sub_dir, os.path.join(GOUT, "raw")):
            os.makedirs(d, exist_ok=True)
            for name in os.listdir(d):
                path = os.path.join(d, name)
                if os.path.isfile(path):
                    os.remove(path)
        if os.path.exists(os.path.join(GJOURNAL, "journal.json")):
            self.problem("a previous exercise did not finish restoring %s; the original is in %s. Compare, "
                         "put it back by hand and delete that directory, then run again" % (GCONFIG, GJOURNAL))
            return False
        rc, out, _ = self.cli(["status", "--json"])
        if rc != 0:
            self.problem("rift is not answering in the guest (`status` exited %d)" % rc)
            return False
        try:
            import plistlib
            with open(GPLIST, "rb") as fh:
                self.rift_out = plistlib.load(fh).get("StandardOutPath") or self.rift_out
        except (OSError, ValueError):
            pass
        self.meta = guest_meta()
        with open(GCONFIG, "rb") as fh:
            self.config_sha = hashlib.sha256(fh.read()).hexdigest()
        self.found = self.snapshot()
        if not self.found["config"]:
            self.problem("`execute config get` did not answer; nothing could be restored")
            return False
        for d in self.displays():
            self.vol(d.get("uuid"), "<UUID>")
            for s in d.get("space_ids") or []:
                self.vol(s, "<SPACE>", "space")
        return True

    def snapshot(self):
        ds = self.displays()
        snap = {"displays": {}, "workspaces": {}, "config": self.config(), "cli_subs": None, "apps": {},
                "windows": set()}
        for d in ds:
            snap["displays"][d.get("uuid")] = {"space": d.get("space"),
                                               "active": sorted(d.get("active_space_ids") or []),
                                               "space_ids": list(d.get("space_ids") or [])}
            s = d.get("space")
            if s is None:
                continue
            wl = self.q("workspace-layout", "--space-id", str(s)) or []
            snap["workspaces"][s] = [(w.get("name"), w.get("layout_mode"), w.get("is_active")) for w in wl]
            for w in self.wins(s):
                snap["windows"].add(w.get("window_server_id"))
        rc, out, _ = self.cli(["subscribe", "list-cli"])
        try:
            snap["cli_subs"] = json.loads(out) if rc == 0 else None
        except ValueError:
            pass
        for app in ("TextEdit",):
            snap["apps"][app] = subprocess.run(["pgrep", "-x", app], capture_output=True).returncode == 0
        return snap

    def start_taps(self):
        self.tap = EventTap("*", os.path.join(GOUT, "events.jsonl"))
        self.tap_one = EventTap("focused_window_changed", os.path.join(GOUT, "events-focused.jsonl"))
        os.makedirs(self.cli_sub_dir, exist_ok=True)
        recorder = os.path.join(GOUT, "cli-sub.sh")
        with open(recorder, "w") as fh:
            fh.write(RECORDER % self.cli_sub_dir)
        os.chmod(recorder, 0o755)
        self.vol(recorder, "<RECORDER>")
        before = (self.found or {}).get("cli_subs") or {}
        if any(s.get("event") == "*" for s in before.get("cli_subscriptions", [])):
            self.notes.append("a `*` CLI subscription existed before the run; `subscribe cli` was not exercised")
            return
        self.step("subscribe cli", ["subscribe", "cli", "--event", "*", "--command", recorder],
                  before=lambda: (self.q_list_cli() or {}).get("total_count"),
                  check=lambda b, a: a == (b or 0) + 1, form="subscribe cli")
        time.sleep(1.0)
        if not self.tap.alive():
            self.problem("`subscribe mach *` exited at once: %s" % self.tap.stop())

    def stop_taps(self):
        """Before save-and-exit, which takes every subscriber down with rift.

        The two background subscribers are `subscribe mach` itself, so they
        are recorded as its steps: alive to the end, and delivering events
        (all kinds, or only the one asked for).
        """
        self.drain()
        if self.tap_one:
            self.focused_only = self.tap_one.read()
            alive = self.tap_one.alive()
            err = self.tap_one.stop()
            kinds = sorted({e.get("type") for e in self.focused_only if e.get("type")})
            self.steps["subscribe mach [focused_window_changed]"] = {
                "argv": ["subscribe", "mach", "focused_window_changed"], "exit": None, "success": alive,
                "stdout": {"jsonl_types": kinds}, "events": kinds,
                "effect": {"observed": kinds == ["focused_window_changed"]}}
            if err:
                self.steps["subscribe mach [focused_window_changed]"]["stderr"] = describe_stderr(err)
        if self.tap:
            self.tap_alive_at_end = self.tap.alive()
            err = self.tap.stop()
            kinds = sorted({e.get("type") for _, e in self.events if e.get("type")})
            self.steps["subscribe mach [*]"] = {
                "argv": ["subscribe", "mach", "*"], "exit": None, "success": self.tap_alive_at_end,
                "stdout": {"jsonl_types": kinds}, "events": kinds, "effect": {"observed": bool(kinds)}}
            if err:
                self.steps["subscribe mach [*]"]["stderr"] = describe_stderr(err)
        self.tap = self.tap_one = None

    def q_list_cli(self):
        rc, out, _ = self.cli(["subscribe", "list-cli"])
        try:
            return json.loads(out) if rc == 0 else None
        except ValueError:
            return None

    def setup_windows(self):
        """Five TextEdit documents of our own, tiled on one desktop, and one
        more left floating.

        `open -F` so TextEdit does not bring back documents some earlier run
        left open, and our own file names so nothing else is mistaken for a
        test window. TextEdit resizes freely, so no slot falls under an app's
        minimum size.
        """
        self.label = "(setup)"
        # The built-in display, whatever the last harness left focused: new
        # windows open where the menu bar and pointer are, and a desktop on
        # the display at x=-1864 cannot hold a scrolling strip (its columns
        # spill onto the main display, which then takes the windows over).
        displays = self.displays()
        main = min(displays, key=lambda d: abs(((d.get("frame") or {}).get("origin") or {}).get("x", 0)),
                   default=None)
        if main is None or main.get("space") is None:
            self.problem("no display with a desktop rift manages; nothing to test on")
            return False
        self.cli(["execute", "display", "focus", "--uuid", main["uuid"]])
        self.cli(["execute", "display", "move-mouse-to-uuid", main["uuid"]])
        # A desktop of its own: whatever the last harness left on the main
        # display's desktops -- tiled windows, a layout mode, a second
        # workspace -- stays out of the measurement, and the desktop starts
        # from rift's defaults every time. Made with the command under test,
        # and destroyed with it at the end (phase_teardown).
        uuid = main["uuid"]
        self.main = main
        before_ids = list(main.get("space_ids") or [])
        self.step("execute space create", ["execute", "space", "create"],
                  before=lambda: list((self.main_now() or {}).get("space_ids") or []),
                  check=lambda b, a: len(a) == len(b) + 1, timeout=6.0)
        made = [x for x in (self.main_now() or {}).get("space_ids") or [] if x not in before_ids]
        if len(made) != 1:
            self.problem("`space create` made %d desktops on the main display, not one; nothing to test on"
                         % len(made))
            return False
        self.made = made[0]
        self.vol(self.made, "<SPACE>", "space")
        if not self.wait(lambda: self.shown(uuid) == self.made, 4.0):
            gi = self.global_index(self.made)
            if gi:
                self.cli(["execute", "space", "switch-to", str(gi)])
            if not self.wait(lambda: self.shown(uuid) == self.made, 6.0):
                self.problem("the desktop `space create` made is not shown; nothing to test on")
                return False
        main = self.main_now()
        paths = []
        for i in range(1, N_TILED + 1):
            p = os.path.join(DOCS, "cli-contract-%d.txt" % i)
            with open(p, "w") as fh:
                fh.write("cli-contract test document %d\n" % i)
            paths.append(p)
        subprocess.run(["open", "-F", "-a", "TextEdit"] + paths, capture_output=True, timeout=30)

        def ours():
            got = []
            for d in self.displays():
                s = d.get("space")
                if s is None:
                    continue
                got.extend(w for w in self.wins(s) if w.get("app_name") == "TextEdit"
                           and str(w.get("title", "")).startswith("cli-contract-"))
            return got
        if not self.wait(lambda: len(ours()) >= N_TILED, 25.0, 1.0):
            self.problem("only %d of %d test windows appeared" % (len(ours()), N_TILED))
            return False
        for w in ours():
            if not any(wkey(x.get("id")) == wkey(w.get("id")) for x in self.wins(main["space"])):
                self.cli(["execute", "window", "focus", "--window-id", json.dumps(w["id"])])
                time.sleep(0.5)
                self.cli(["execute", "display", "move-window", "--uuid", main["uuid"]])
                time.sleep(0.8)
        import chaos
        chaos.TEST_APPS = ["TextEdit"]
        chaos.tile_all()
        mine = ours()
        mine_ids = {m.get("window_server_id") for m in mine}
        by_space = {}
        for d in self.displays():
            s = d.get("space")
            if s is not None:
                by_space[s] = [w for w in self.wins(s) if w.get("window_server_id") in mine_ids]
        self.S = self.made
        for d in self.displays():
            if d.get("uuid") == main["uuid"]:
                self.main = d
            elif d.get("space") is not None and self.other is None:
                self.other = d
        strays = len(mine) - len(by_space.get(self.S, []))
        if self.main is None or strays:
            self.problem("%d test window(s) are not on the main display's desktop %s" % (strays, self.S))
            return False
        self.cli(["execute", "workspace", "set-layout", "bsp"])
        self.cli(["execute", "layout", "balance"])
        lay = self.lay()
        tiled = [k for k in leaves(lay) if k in {wkey(w.get("id")) for w in mine}]
        if len(tiled) < N_TILED - 1:
            self.problem("only %d test windows tiled on desktop %s; every layout result would be vacuous"
                         % (len(tiled), self.S))
            return False
        self.W = tiled
        for w in mine:
            k = wkey(w.get("id"))
            self.wsid[k] = w.get("window_server_id")
        self.register_windows()
        fpath = os.path.join(DOCS, "cli-contract-float.txt")
        with open(fpath, "w") as fh:
            fh.write("cli-contract floating document\n")
        subprocess.run(["open", "-a", "TextEdit", fpath], capture_output=True, timeout=30)

        def float_window():
            for w in self.wins():
                if str(w.get("title", "")).startswith("cli-contract-float"):
                    return w
            return None
        if not self.wait(lambda: float_window() is not None, 15.0, 0.5):
            self.problem("the floating test window did not appear on desktop %s" % self.S)
            return False
        fw = float_window()
        self.F = wkey(fw.get("id"))
        self.wsid[self.F] = fw.get("window_server_id")
        self.register_windows()
        if self.F not in floating(self.lay()):
            self.notes.append("the extra window came up tiled; floating it")
            self.focus(self.F)
            self.cli(["execute", "window", "toggle-float"])
        say("  %d windows tiled on desktop %s in bsp, one floating; displays: %d"
            % (len(self.W), self.S, len(self.displays())))
        return True

    def register_windows(self):
        for k, wsid in self.wsid.items():
            self.vol(wjson(k), "<WINDOW_ID>")
            self.vol("WindowId { pid: %d, idx: %d }" % k, "<WINDOW_ID>")
            self.vol(wsid, "<WSID>", "wsid")
            self.vol(k[0], "<PID>", "pid")

    # ------------------------------------------------------------- phases

    def phase_probes(self):
        """Every query form, in a state built for it."""
        S = str(self.S)
        W0 = self.W[0]
        for name, form, args in (
                ("query windows --space-id <S>", "query windows", ["query", "windows", "--space-id", S]),
                ("query windows", "query windows", ["query", "windows"]),
                ("query window [tiled]", "query window", ["query", "window", wjson(W0)]),
                ("query window [floating]", "query window", ["query", "window", wjson(self.F)]),
                ("query window [debug-text id]", "query window",
                 ["query", "window", "WindowId { pid: %d, idx: %d }" % W0]),
                ("query workspaces", "query workspaces", ["query", "workspaces"]),
                ("query workspaces --space-id <S>", "query workspaces", ["query", "workspaces", "--space-id", S]),
                ("query workspace-layout", "query workspace-layout", ["query", "workspace-layout"]),
                ("query workspace-layout --space-id <S>", "query workspace-layout",
                 ["query", "workspace-layout", "--space-id", S]),
                ("query workspace-layout --workspace-id 0", "query workspace-layout",
                 ["query", "workspace-layout", "--workspace-id", "0"]),
                ("query layout", "query layout", ["query", "layout"]),
                ("query layout --space-id <S>", "query layout", ["query", "layout", "--space-id", S]),
                ("query layout --workspace-id 0", "query layout", ["query", "layout", "--workspace-id", "0"]),
                ("query layout --space-id <S> --workspace-id 0", "query layout",
                 ["query", "layout", "--space-id", S, "--workspace-id", "0"]),
                ("query displays", "query displays", ["query", "displays"]),
                ("query applications", "query applications", ["query", "applications"]),
                ("query metrics", "query metrics", ["query", "metrics"]),
                ("status --json", "status", ["status", "--json"]),
                ("execute config get", "config get", ["execute", "config", "get"]),
                ("subscribe list-cli", "subscribe list-cli", ["subscribe", "list-cli"])):
            self.probe(name, form, args)

    def mode_probe(self, mode):
        S = str(self.S)
        self.probe("query layout --space-id <S> [%s]" % mode, "query layout", ["query", "layout", "--space-id", S])
        self.probe("query workspaces --space-id <S> [all modes]", "query workspaces",
                   ["query", "workspaces", "--space-id", S])
        self.probe("query windows --space-id <S> [all modes]", "query windows",
                   ["query", "windows", "--space-id", S])

    def set_mode(self, mode, first=None):
        tiled = [k for k in leaves(self.lay()) if k in self.W]
        self.focus(first or (tiled[0] if tiled else self.W[0]), quiet=True)
        self.step("execute workspace set-layout [%s]" % mode, ["execute", "workspace", "set-layout", mode],
                  before=self.lay, check=lambda b, a: (a or {}).get("mode") == mode)

    def phase_window(self):
        L = self.lay
        W = self.W
        self.focus(W[1])
        self.step("execute window focus [--window-id]",
                  ["execute", "window", "focus", "--window-id", wjson(W[0]),
                   "--window-server-id", str(self.wsid[W[0]])],
                  before=L, check=lambda b, a: focused(a) == W[0])
        self.focus(W[0])
        self.step("execute window focus [direction]",
                  ["execute", "window", "focus", neighbour_direction(L(), W[0])],
                  before=L, check=lambda b, a: focused(a) not in (None, focused(b)))
        self.focus(W[0])
        self.step("execute window toggle-float [float]", ["execute", "window", "toggle-float"],
                  before=L, check=lambda b, a: W[0] in floating(a))
        self.step("execute window toggle-float [tile again]", ["execute", "window", "toggle-float"],
                  before=L, check=lambda b, a: W[0] not in floating(a) and W[0] in leaves(a))
        self.focus(W[0])
        for label, idx in (("execute window toggle-fullscreen", 0), ("execute window toggle-fullscreen-within-gaps", 1)):
            verb = label.split()[-1]
            self.step(label + " [on]", ["execute", "window", verb], before=L,
                      check=lambda b, a, i=idx: (fullscreen_of(a, W[0]) or (False, False))[i] is True)
            self.step(label + " [off]", ["execute", "window", verb], before=L,
                      check=lambda b, a, i=idx: (fullscreen_of(a, W[0]) or (True, True))[i] is False)
        # The default axis is horizontal, and bsp only resizes along a split
        # of that orientation above the window: a window with none (the tree
        # here can be a vertical stack at the top) is correctly left alone.
        across = [k for k in leaves_under(L(), "horizontal") if k in W] or [W[0]]
        self.focus(across[0])
        self.step("execute window resize-grow", ["execute", "window", "resize-grow"], before=L,
                  check=changed(sig_weights))
        self.step("execute window resize-shrink", ["execute", "window", "resize-shrink"], before=L,
                  check=changed(sig_weights))
        self.step("execute window resize-by", ["execute", "window", "resize-by", "0.05"], before=L,
                  check=changed(sig_weights))
        self.step("execute window resize-grow [--orientation smart]",
                  ["execute", "window", "resize-grow", "--orientation", "smart"], before=L,
                  check=changed(sig_weights))
        self.step("execute layout balance", ["execute", "layout", "balance"], before=L,
                  check=lambda b, a: balanced(a) and sig_weights(a) != sig_weights(b))

    def phase_bsp(self):
        L = self.lay
        self.mode_probe("bsp")
        self.focus(leaves(L())[0])
        self.step("execute layout rotate [90]", ["execute", "layout", "rotate", "90"], before=L,
                  check=changed(lambda l: (sig_kinds(l), leaves(l))))
        self.step("execute layout rotate [270]", ["execute", "layout", "rotate", "270"], before=L,
                  check=changed(lambda l: (sig_kinds(l), leaves(l))))
        self.step("execute layout mirror [y]", ["execute", "layout", "mirror", "y"], before=L,
                  check=changed(sig_frames))
        self.step("execute layout mirror [y again]", ["execute", "layout", "mirror", "y"], before=L,
                  check=changed(sig_frames))
        order = leaves(L())
        a, z = order[0], order[-1]
        self.step("execute layout swap-windows", ["execute", "layout", "swap-windows", wjson(a), wjson(z)],
                  before=L, check=changed(leaves))
        self.step("execute layout swap-windows [back]", ["execute", "layout", "swap-windows", wjson(a), wjson(z)],
                  before=L, check=changed(leaves))
        first = leaves(L())[0]
        self.focus(first)
        self.step("execute layout move-node", ["execute", "layout", "move-node", neighbour_direction(L(), first)],
                  before=L, check=changed(sig_struct))
        tiled_focus = leaves(L())[0]
        self.focus(tiled_focus)
        self.step("execute layout toggle-focus-float [to floating]", ["execute", "layout", "toggle-focus-float"],
                  before=L, check=lambda b, a: focused(a) == self.F)
        self.step("execute layout toggle-focus-float [to tiled]", ["execute", "layout", "toggle-focus-float"],
                  before=L, check=lambda b, a: focused(a) is not None and focused(a) != self.F)
        self.focus(leaves(L())[0])
        self.step("execute layout toggle-orientation", ["execute", "layout", "toggle-orientation"], before=L,
                  check=changed(sig_kinds))
        self.step("execute layout toggle-orientation [back]", ["execute", "layout", "toggle-orientation"],
                  before=L, check=changed(sig_kinds))

    def phase_traditional(self):
        L = self.lay
        self.set_mode("traditional")
        self.mode_probe("traditional")
        self.focus(leaves(L())[0])
        self.step("execute layout ascend", ["execute", "layout", "ascend"], before=L, check=changed(sig_selected))
        self.step("execute layout descend", ["execute", "layout", "descend"], before=L, check=changed(sig_selected))
        self.cli(["execute", "layout", "ascend"])
        self.step("execute layout toggle-stack [stack]", ["execute", "layout", "toggle-stack"], before=L,
                  check=lambda b, a: stacked(a) and not stacked(b))
        self.probe("query layout --space-id <S> [traditional, stacked]", "query layout",
                   ["query", "layout", "--space-id", str(self.S)])
        self.step("execute layout toggle-stack [unstack]", ["execute", "layout", "toggle-stack"], before=L,
                  check=lambda b, a: not stacked(a) and stacked(b))
        # Only in traditional. In bsp, `unjoin` and `consume-or-expel-window`
        # on a leaf with a grandparent panic the reactor ("node without
        # metadata", bsp.rs, through the menu bar's layout query) and take the
        # guest's rift down for every harness after this one.
        if (L() or {}).get("mode") != "traditional":
            self.problem("desktop %s is not in traditional mode; join/unjoin/consume-or-expel not run, since in "
                         "bsp they can crash rift" % self.S)
            return
        first = leaves(L())[0]
        self.focus(first)
        self.step("execute layout join-window", ["execute", "layout", "join-window", neighbour_direction(L(), first)],
                  before=L, check=changed(sig_struct))
        self.step("execute layout unjoin", ["execute", "layout", "unjoin"], before=L, check=changed(sig_struct))
        first = leaves(L())[0]
        self.focus(first)
        towards = neighbour_direction(L(), first)
        self.step("execute layout consume-or-expel-window [consume]",
                  ["execute", "layout", "consume-or-expel-window", towards], before=L, check=changed(sig_struct))
        self.step("execute layout consume-or-expel-window [expel]",
                  ["execute", "layout", "consume-or-expel-window", towards], before=L, check=changed(sig_struct))

    def phase_stack(self):
        L = self.lay
        self.set_mode("stack")
        self.mode_probe("stack")
        self.focus(leaves(L())[0])
        # Next and previous walk a stack and nothing else (`--focus
        # stack.next`); in bsp they correctly do nothing, so they are run here.
        for label, verb in (("execute window next", ["window", "next"]), ("execute window prev", ["window", "prev"]),
                            ("execute layout next-window", ["layout", "next-window"]),
                            ("execute layout prev-window", ["layout", "prev-window"])):
            self.step(label, ["execute"] + verb, before=L,
                      check=lambda b, a: focused(a) is not None and focused(a) != focused(b))

    def phase_master(self):
        L = self.lay
        self.set_mode("master_stack")
        self.mode_probe("master_stack")
        self.focus(leaves(L())[0])
        self.step("execute layout adjust-master-ratio [+]", ["execute", "layout", "adjust-master-ratio", "0.1"],
                  before=L, check=changed(lambda l: (sig_weights(l), sig_frames(l))))
        self.step("execute layout adjust-master-ratio [-]", ["execute", "layout", "adjust-master-ratio", "--", "-0.1"],
                  before=L, check=changed(lambda l: (sig_weights(l), sig_frames(l))))
        self.step("execute layout adjust-master-count [+]", ["execute", "layout", "adjust-master-count", "1"],
                  before=L, check=lambda b, a: len(masters(a)) == len(masters(b)) + 1)
        self.step("execute layout adjust-master-count [-]", ["execute", "layout", "adjust-master-count", "--", "-1"],
                  before=L, check=lambda b, a: len(masters(a)) == len(masters(b)) - 1)
        stackers = [k for k in leaves(L()) if k not in masters(L())]
        if stackers:
            self.focus(stackers[-1])
        self.step("execute layout promote-to-master", ["execute", "layout", "promote-to-master"], before=L,
                  check=changed(masters))
        self.step("execute layout swap-master-stack", ["execute", "layout", "swap-master-stack"], before=L,
                  check=changed(masters))

    def phase_scrolling(self):
        """Two columns, the first one selected, nudged right a little.

        The window server takes a window off its desktop in two cases this
        layout produces: a column laid entirely off the display (the strip
        puts every column that does not fit there) and a column moved across
        the seam with the second display, which sits left of the main one
        (programmatic seam straddles are relocated -- see docs). Either way
        the second display's desktop then owns the window and it leaves the
        workspace. So: two columns, which at the default width always overlap
        the main display, the first selected so nothing lies left of it, and
        the strip only ever scrolled right, away from the seam. Three windows
        are floated for the phase and tiled again in the next one.
        """
        L = self.lay
        # Narrow columns for the phase, restored after it: at the default
        # width the second column's centre lies past the display's edge, and
        # the window server has been seen to hand such a window to the other
        # display. At 0.4 both columns stay wholly on the main display, centred
        # or not.
        key = "settings.layout.scrolling.column_width_ratio"
        ratio = (((self.config() or {}).get("settings") or {}).get("layout") or {}).get("scrolling", {}).get(
            "column_width_ratio")
        if ratio is not None:
            self.cli(["execute", "config", "set", key, "0.4"])
        try:
            self._scrolling_steps()
        finally:
            if ratio is not None:
                self.cli(["execute", "config", "set", key, json.dumps(ratio)])

    def _scrolling_steps(self):
        L = self.lay
        order = leaves(L())
        self.parked = order[2:]
        for k in self.parked:
            self.focus(k, quiet=True)
            self.cli(["execute", "window", "toggle-float"])
            self.wait(lambda k=k: k in floating(L()), 3.0)
        self.set_mode("scrolling", first=leaves(L())[0])
        self.mode_probe("scrolling")
        self.focus(leaves(L())[0])
        # The strip only scrolls rightward from its first column (offset 0 is
        # the clamp), and a scroll moves the columns left -- toward the seam.
        # Centred first, the selected column has room: a tenth of its width
        # keeps it clear of the second display, and the snap brings it back.
        self.step("execute layout center-selection [on]", ["execute", "layout", "center-selection"], before=L,
                  check=changed(sig_frames))
        self.step("execute layout scroll-strip", ["execute", "layout", "scroll-strip", "0.1"], before=L,
                  check=changed(sig_frames))
        self.step("execute layout snap-strip", ["execute", "layout", "snap-strip"], before=L,
                  check=changed(sig_frames))
        self.step("execute layout center-selection [off]", ["execute", "layout", "center-selection"], before=L,
                  check=changed(sig_frames))
        time.sleep(1.5)  # the window server moves a window a beat after rift does
        if self.debug:
            self.dump("scrolling-end", {"after": L(), "where": self.debug_where()})
        lost = [k for k in order[:2] if k not in leaves(L())]
        # Recorded, not failed: whether a column leaves for the other display
        # is the window server's decision and has been seen both ways. The
        # window is fetched back so the phases after this one have it.
        self.steps["execute workspace set-layout [scrolling]"]["windows_left_desktop"] = len(lost)
        for k in lost:
            self.notes.append("a scrolling column left desktop %s for another display; fetched back" % self.S)
            self.fetch_back(k)
        # Back to bsp with all five, so the phases after this one find the
        # tree they always found.
        self.cli(["execute", "workspace", "set-layout", "bsp"])
        self.wait(lambda: (L() or {}).get("mode") == "bsp", 3.0)
        for k in self.W:
            if k in leaves(L()):
                continue
            if not any(wkey(w.get("id")) == k for w in self.wins()):
                self.fetch_back(k)
            if k in floating(L()):
                self.focus(k, quiet=True)
                self.cli(["execute", "window", "toggle-float"])
                self.wait(lambda k=k: k in leaves(L()), 3.0)

    def fetch_back(self, key):
        """Bring a test window that ended up on another display back to the
        test desktop."""
        self.focus(key, quiet=True)
        self.cli(["execute", "display", "move-window", "--uuid", self.main["uuid"]])
        self.wait(lambda: any(wkey(w.get("id")) == key for w in self.wins()), 4.0)

    def ws_state(self):
        wl = self.q("workspaces", "--space-id", str(self.S)) or []
        return [(w.get("index"), w.get("is_active"), w.get("window_count")) for w in wl]

    def phase_workspace(self):
        self.set_mode("bsp")
        for k in self.W:
            if k in leaves(self.lay()):
                continue
            if not any(wkey(w.get("id")) == k for w in self.wins()):
                self.fetch_back(k)
            if k in floating(self.lay()):
                self.focus(k, quiet=True)
                self.cli(["execute", "window", "toggle-float"])
                self.wait(lambda k=k: k in leaves(self.lay()), 3.0)
        if len([k for k in self.W if k in leaves(self.lay())]) != len(self.W):
            self.problem("not every test window is tiled on desktop %s when the workspace steps start" % self.S)
        self.focus(self.W[0], quiet=True)
        self.step("execute workspace toggle-layout [to stack]",
                  ["execute", "workspace", "toggle-layout", "bsp", "stack"],
                  before=self.lay, check=lambda b, a: (a or {}).get("mode") == "stack")
        self.step("execute workspace toggle-layout [back]",
                  ["execute", "workspace", "toggle-layout", "bsp", "stack"],
                  before=self.lay, check=lambda b, a: (a or {}).get("mode") == "bsp")
        St = self.ws_state

        def active(st):
            return [i for i, act, _ in st if act]
        count0 = len(St())
        self.step("execute workspace create", ["execute", "workspace", "create"], before=St,
                  check=lambda b, a: len(a) == len(b) + 1)
        if len(St()) < 2:
            self.problem("`workspace create` made no second workspace; the workspace steps are vacuous")
        self.probe("query workspaces --space-id <S> [two workspaces]", "query workspaces",
                   ["query", "workspaces", "--space-id", str(self.S)])
        self.step("execute workspace switch", ["execute", "workspace", "switch", "1"], before=St,
                  check=lambda b, a: active(a) == [1])
        self.step("execute workspace switch [back]", ["execute", "workspace", "switch", "0"], before=St,
                  check=lambda b, a: active(a) == [0])
        self.step("execute workspace next", ["execute", "workspace", "next"], before=St,
                  check=lambda b, a: active(a) == [1])
        self.step("execute workspace prev", ["execute", "workspace", "prev"], before=St,
                  check=lambda b, a: active(a) == [0])
        self.step("execute workspace last", ["execute", "workspace", "last"], before=St,
                  check=lambda b, a: active(a) == [1])
        self.cli(["execute", "workspace", "switch", "0"])
        self.wait(lambda: active(St()) == [0], 3.0)
        mover = self.W[-1]
        self.focus(mover)

        def counts(st):
            return [c for _, _, c in st]
        self.step("execute workspace move-window", ["execute", "workspace", "move-window", "1"], before=St,
                  check=lambda b, a: len(a) > 1 and counts(a)[1] == counts(b)[1] + 1)
        self.cli(["execute", "workspace", "switch", "1"])
        self.wait(lambda: active(St()) == [1], 3.0)
        self.focus(mover, quiet=True)
        self.step("execute workspace move-window [--follow]",
                  ["execute", "workspace", "move-window", "0", "--follow"], before=St,
                  check=lambda b, a: active(a) == [0] and len(a) > 1 and counts(a)[1] == counts(b)[1] - 1)
        self.cli(["execute", "workspace", "switch", "1"])
        self.wait(lambda: active(St()) == [1], 3.0)
        self.step("execute workspace destroy", ["execute", "workspace", "destroy"], before=St,
                  check=lambda b, a: len(a) == len(b) - 1)
        if len(St()) != count0:
            self.problem("desktop %s has %d workspaces after the workspace steps, %d before"
                         % (self.S, len(St()), count0))
            for _ in range(3):
                if len(St()) <= count0:
                    break
                self.cli(["execute", "workspace", "switch", str(len(St()) - 1)])
                self.cli(["execute", "workspace", "destroy"])
                time.sleep(0.5)
        self.cli(["execute", "workspace", "switch", "0"])
        self.focus(self.W[0], quiet=True)

    # Each: the subcommand, the argument(s) to set, the key it lands on, and a
    # function from the original value to the argv that puts it back.
    def phase_config(self):
        cfg = self.found["config"]

        def get(c, dotted):
            for part in dotted.split("."):
                c = (c or {}).get(part) if isinstance(c, dict) else None
            return c

        def pick(orig, *choices):
            for c in choices:
                if c != orig:
                    return c
            return choices[0]

        def num(v):
            # repr, not %g: the restore has to put back the exact float.
            return repr(v) if isinstance(v, float) else str(v)

        def boolstr(v):
            return "true" if v else "false"
        o = get(cfg, "settings.layout.gaps.outer") or {}
        i = get(cfg, "settings.layout.gaps.inner") or {}
        plan = [
            ("set-animate", "settings.animate", lambda v: [boolstr(not v)], lambda v: [boolstr(v)]),
            ("set-animation-duration", "settings.animation_duration",
             lambda v: [num(pick(v, 0.35, 0.4))], lambda v: [num(v)]),
            ("set-animation-fps", "settings.animation_fps", lambda v: [num(pick(v, 90.0, 60.0))], lambda v: [num(v)]),
            ("set-animation-easing", "settings.animation_easing", lambda v: [pick(v, "linear", "ease_in_out")],
             lambda v: [v]),
            # These three take no value in this build: a `bool` positional is
            # a clap SetTrue flag that no argument can set, so the bare
            # subcommand always sends false and `true`/`false` are rejected
            # ("0 values required"). The key is put to true first through
            # `config set`, so turning it off is observable, and it is
            # restored the same way.
            ("set-mouse-follows-focus", "settings.mouse_follows_focus", None, None),
            ("set-mouse-hides-on-focus", "settings.mouse_hides_on_focus", None, None),
            ("set-focus-follows-mouse", "settings.focus_follows_mouse", None, None),
            ("set-stack-offset", "settings.layout.stack.stack_offset", lambda v: [num(pick(v, 12.0, 20.0))],
             lambda v: [num(v)]),
            ("set-stack-default-orientation", "settings.layout.stack.default_orientation",
             lambda v: [pick(v, "same", "perpendicular")], lambda v: [v]),
            ("set-outer-gaps", "settings.layout.gaps.outer",
             lambda v: [num(pick(o.get("top"), 9.0, 11.0))] * 4,
             lambda v: [num(v.get("top")), num(v.get("left")), num(v.get("bottom")), num(v.get("right"))]),
            ("set-inner-gaps", "settings.layout.gaps.inner",
             lambda v: [num(pick(i.get("horizontal"), 9.0, 11.0))] * 2,
             lambda v: [num(v.get("horizontal")), num(v.get("vertical"))]),
            # No more names than default_workspace_count, so a rename, not an
            # extra name.
            ("set-workspace-names", "virtual_workspaces.workspace_names",
             lambda v: ["cli-contract-%d" % n for n in range(len(v or []) or 1)], lambda v: list(v or [])),
            ("set", "settings.animate", lambda v: ["settings.animate", json.dumps(not v)],
             lambda v: ["settings.animate", json.dumps(v)]),
        ]
        for sub, key, setter, restorer in plan:
            orig = get(cfg, key)
            if orig is None and sub != "set-workspace-names":
                self.notes.append("config key %s absent; %s not exercised" % (key, sub))
                continue
            label = "execute config %s" % sub
            if setter is None:
                self.cli(["execute", "config", "set", key, "true"])
                self.step(label, ["execute", "config", sub], before=lambda: None,
                          check=lambda b, a, k=key: get(self.config(), k) is False, form="config")
                self.step(label + " [restore]", ["execute", "config", "set", key, json.dumps(orig)],
                          before=lambda: None, check=lambda b, a, k=key, ov=orig: get(self.config(), k) == ov,
                          form="config")
            else:
                args = ["execute", "config", sub] + setter(orig)
                self.step(label, args, before=lambda: None,
                          check=lambda b, a, k=key, ov=orig: get(self.config(), k) != ov, form="config")
                self.step(label + " [restore]", ["execute", "config", sub] + restorer(orig), before=lambda: None,
                          check=lambda b, a, k=key, ov=orig: get(self.config(), k) == ov, form="config")
            if get(self.config(), key) != orig:
                self.problem("RESTORE FAILED: config %s is %r, was %r" % (key, get(self.config(), key), orig))
        self.step("execute config get", ["execute", "config", "get"], form="config get")
        self.config_save_reload()
        now = self.config()
        if now != cfg:
            self.problem("RESTORE FAILED: the runtime config differs from the one found at %s"
                         % ", ".join(config_diff(cfg, now)[:8]))

    def config_save_reload(self):
        """`config save` writes the runtime config over the guest's
        hand-commented config.toml. The original bytes are journalled to a
        directory a reboot does not clear, put back the moment the save has
        been seen, and checked by hash."""
        with open(GCONFIG, "rb") as fh:
            original = fh.read()
        digest = hashlib.sha256(original).hexdigest()
        os.makedirs(GJOURNAL, exist_ok=True)
        backup = os.path.join(GJOURNAL, "config.toml")
        with open(backup, "wb") as fh:
            fh.write(original)
        with open(os.path.join(GJOURNAL, "journal.json"), "w") as fh:
            fh.write(json.dumps({"path": GCONFIG, "sha256": digest, "backup": backup}))

        def file_hash():
            with open(GCONFIG, "rb") as fh:
                return hashlib.sha256(fh.read()).hexdigest()
        try:
            self.step("execute config save", ["execute", "config", "save"], before=file_hash,
                      check=lambda b, a: a != b)
        finally:
            with open(GCONFIG, "wb") as fh:
                fh.write(original)
                fh.flush()
                os.fsync(fh.fileno())
        if file_hash() != digest:
            self.problem("RESTORE FAILED: %s does not match its original; the original is %s" % (GCONFIG, backup))
            return
        os.remove(os.path.join(GJOURNAL, "journal.json"))
        os.remove(backup)
        try:
            os.rmdir(GJOURNAL)
        except OSError:
            pass
        time.sleep(3.0)  # hot_reload picks the restored file up
        self.step("execute config reload", ["execute", "config", "reload"], before=self.config,
                  check=lambda b, a: a == self.found["config"])

    def active_display(self):
        for d in self.displays():
            if d.get("is_active_context"):
                return d.get("uuid")
        return None

    def pointer(self):
        import ctypes
        cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

        class CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = CGPoint
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        ev = cg.CGEventCreate(None)
        p = cg.CGEventGetLocation(ev)
        cf.CFRelease(ev)
        return p.x, p.y

    def pointer_on(self, uuid):
        x, y = self.pointer()
        for d in self.displays():
            if d.get("uuid") == uuid:
                f = d.get("frame") or {}
                o, s = f.get("origin", {}), f.get("size", {})
                return o.get("x", 0) - 1 <= x <= o.get("x", 0) + s.get("width", 0) + 1 \
                    and o.get("y", 0) - 40 <= y <= o.get("y", 0) + s.get("height", 0) + 1
        return False

    def display_index(self, uuid):
        """`--index` counts displays left to right (screens_in_physical_order),
        not in the order `query displays` lists them."""
        def origin(d):
            o = (d.get("frame") or {}).get("origin") or {}
            return (o.get("x", 0), o.get("y", 0))
        for i, d in enumerate(sorted(self.displays(), key=origin)):
            if d.get("uuid") == uuid:
                return i
        return None

    def phase_display(self):
        if self.other is None:
            for label in ("execute display move-window [--index]", "execute display focus [--index]",
                          "execute display move-mouse-to-index"):
                self.notes.append("%s: one display only, not exercised" % label)
            return
        main_u, other_u = self.main["uuid"], self.other["uuid"]
        other_s = self.other["space"]
        mi, oi = self.display_index(main_u), self.display_index(other_u)

        def where_F():
            for s in (self.S, other_s):
                if any(wkey(w.get("id")) == self.F for w in self.wins(s)):
                    return s
            return None
        # The floating window goes over first: focusing a display focuses a
        # window on it, and one with nothing rift manages only gets the
        # pointer, which leaves the active display where it was.
        self.focus(self.F)
        self.step("execute display move-window [--index]", ["execute", "display", "move-window", "--index", str(oi)],
                  before=where_F, check=lambda b, a: a == other_s)
        self.focus(self.W[0], quiet=True)
        self.step("execute display focus [--index]", ["execute", "display", "focus", "--index", str(oi)],
                  before=self.active_display, check=lambda b, a: a == other_u)
        self.step("execute display focus [--uuid]", ["execute", "display", "focus", "--uuid", main_u],
                  before=self.active_display, check=lambda b, a: a == main_u)
        ox = (self.other.get("frame") or {}).get("origin", {}).get("x", 0)
        mx = (self.main.get("frame") or {}).get("origin", {}).get("x", 0)
        direction = "left" if ox < mx else "right"
        self.step("execute display focus [--direction]", ["execute", "display", "focus", "--direction", direction],
                  before=self.active_display, check=lambda b, a: a == other_u)
        self.focus(self.F, quiet=True)
        self.step("execute display move-window [--uuid, back]",
                  ["execute", "display", "move-window", "--uuid", main_u],
                  before=where_F, check=lambda b, a: a == self.S)
        self.cli(["execute", "display", "focus", "--index", str(mi)])
        self.step("execute display move-mouse-to-index", ["execute", "display", "move-mouse-to-index", str(oi)],
                  check=lambda b, a: self.pointer_on(other_u))
        self.step("execute display move-mouse-to-uuid", ["execute", "display", "move-mouse-to-uuid", main_u],
                  check=lambda b, a: self.pointer_on(main_u))
        self.focus(self.W[0], quiet=True)

    def global_index(self, space):
        import chaos
        order = chaos.all_space_ids(self.displays())
        return order.index(space) + 1 if space in order else None

    def shown(self, uuid):
        for d in self.displays():
            if d.get("uuid") == uuid:
                return d.get("space")
        return None

    def space_view(self):
        """What the space checks look at, in one reading."""
        out = {"main": self.shown(self.main["uuid"]), "active": self.active_display() == self.main["uuid"]}
        if self.other:
            out["other"] = self.shown(self.other["uuid"])
        for d in self.displays():
            if d.get("space") is None:
                continue
            for w in self.wins(d["space"]):
                if wkey(w.get("id")) == self.F:
                    out["F"] = d["space"]
                if w.get("is_focused"):
                    out["focused"] = "F" if wkey(w.get("id")) == self.F else (
                        "mine" if wkey(w.get("id")) in self.wsid else "other")
        return out

    def phase_space(self):
        main_u = self.main["uuid"]
        ids = list(self.main.get("space_ids") or [])
        others = [x for x in ids if x != self.S]
        if not others:
            self.notes.append("the main display has one desktop; space switch/move-window not exercised")
        else:
            pos = ids.index(self.S)
            direction, back = ("right", "left") if pos + 1 < len(ids) else ("left", "right")
            neighbour = ids[pos + 1] if direction == "right" else ids[pos - 1]

            def view():
                v = self.space_view()
                for x in ids:
                    if any(wkey(w.get("id")) == self.F for w in self.wins(x)):
                        v["F_on"] = x
                return v
            self.focus(self.W[0], quiet=True)
            self.step("execute space switch [direction]", ["execute", "space", "switch", direction],
                      before=view, check=lambda b, a: a["main"] == neighbour, timeout=6.0)
            self.step("execute space switch [back]", ["execute", "space", "switch", back],
                      before=view, check=lambda b, a: a["main"] == self.S, timeout=6.0)
            if not self.show_S(back):
                self.problem("the main display did not come back to desktop %s" % self.S)
                return
            gi_n, gi_s = self.global_index(neighbour), self.global_index(self.S)
            self.step("execute space switch-to", ["execute", "space", "switch-to", str(gi_n)],
                      before=view, check=lambda b, a: a["main"] == neighbour, timeout=6.0)
            self.step("execute space switch-to [back]", ["execute", "space", "switch-to", str(gi_s)],
                      before=view, check=lambda b, a: a["main"] == self.S, timeout=6.0)
            if not self.show_S(back):
                self.problem("the main display did not come back to desktop %s" % self.S)
                return
            self.focus(self.F)
            self.step("execute space move-window [--follow]",
                      ["execute", "space", "move-window", str(gi_n), "--follow"],
                      before=view, check=lambda b, a: a.get("F_on") == neighbour and a["main"] == neighbour,
                      timeout=6.0)
            self.focus(self.F, quiet=True)
            self.step("execute space move-window", ["execute", "space", "move-window", str(gi_s)],
                      before=view, check=lambda b, a: a.get("F_on") == self.S, timeout=6.0)
            self.show_S(back)
            if view().get("F_on") != self.S:
                self.problem("the floating test window did not come back to desktop %s" % self.S)
        self.focus(self.W[0], quiet=True)
        self.step("execute space restore-departure", ["execute", "space", "restore-departure"], expect_exit=1,
                  noop="no display departs during this run, so rift has no layout to put back and says so")

    def show_S(self, back=None):
        """Put the main display back on the test desktop: by global index
        first, by an adjacent switch if that does not move it."""
        main_u = self.main["uuid"]
        if self.shown(main_u) == self.S:
            return True
        gi = self.global_index(self.S)
        if gi:
            self.cli(["execute", "space", "switch-to", str(gi)])
            if self.wait(lambda: self.shown(main_u) == self.S, 6.0):
                return True
        for direction in ([back] if back else ["left", "right"]):
            self.cli(["execute", "space", "switch", direction])
            if self.wait(lambda: self.shown(main_u) == self.S, 6.0):
                return True
        return self.shown(main_u) == self.S

    def main_now(self):
        for d in self.displays():
            if self.main and d.get("uuid") == self.main["uuid"]:
                return d
        return None

    def active_ids(self):
        return {d.get("uuid"): sorted(d.get("active_space_ids") or []) for d in self.displays()}

    def phase_activation(self):
        """Deactivate and reactivate the run's own desktop, empty by now.

        The command resolves its desktop through `active_display_space`,
        which skips desktops that are not active -- so the toggle meant to
        reactivate one could land on another display's. Whatever it does is
        recorded; activation lives only in rift's memory, so the restart that
        ends the run puts every desktop back, and the check runs after it.
        """
        if self.main is None or self.made is None or self.shown(self.main["uuid"]) != self.made:
            self.notes.append("the run's own desktop is not shown; activation not exercised")
            return
        target = self.main
        self.cli(["execute", "display", "focus", "--uuid", target["uuid"]])
        self.cli(["execute", "display", "move-mouse-to-uuid", target["uuid"]])
        self.wait(lambda: self.active_display() == target["uuid"], 3.0)
        found = self.active_ids()
        for label, args in (("execute space toggle-activated", ["execute", "space", "toggle-activated"]),
                            ("execute toggle-space-activated", ["execute", "toggle-space-activated"])):
            self.step(label + " [off]", args, before=self.active_ids, check=lambda b, a: a != b)
            self.step(label + " [on]", args, before=self.active_ids, check=lambda b, a: a == found)
            if self.active_ids() != found:
                self.notes.append("%s did not restore desktop activation; the restart at the end resets it"
                                  % label)
                # Start the second pair from the same place as the first.
                found = self.active_ids()
        self.cli(["execute", "display", "focus", "--uuid", self.main["uuid"]])

    def phase_mission(self):
        mc = ((self.found["config"].get("settings") or {}).get("ui") or {}).get("mission_control") or {}
        reason = None
        if not mc.get("enabled"):
            reason = ("settings.ui.mission_control.enabled is false in the guest config, so the "
                      "mission-control actor drops every event")
        for sub in ("show-all", "show-current", "dismiss"):
            self.step("execute mission-control %s" % sub, ["execute", "mission-control", sub],
                      noop=reason or "mission control is enabled; its overlay is not checked")

    def phase_files(self):
        L = self.lay
        saved = os.path.join(GOUT, "saved-layout.ron")
        self.vol(saved, "<PATH>")
        self.focus(self.W[0], quiet=True)
        order = leaves(L())
        self.step("execute save-layout [path]", ["execute", "save-layout", saved],
                  before=lambda: os.path.getsize(saved) if os.path.exists(saved) else -1,
                  check=lambda b, a: a > 0)
        a, z = order[0], order[-1]
        self.cli(["execute", "layout", "swap-windows", wjson(a), wjson(z)])
        self.wait(lambda: leaves(L()) != order, 3.0)
        self.step("execute load-layout [path]", ["execute", "load-layout", saved], before=L,
                  check=lambda b, a_: leaves(a_) == order)
        if leaves(L()) != order:
            self.cli(["execute", "layout", "swap-windows", wjson(a), wjson(z)])

        def mtime():
            return os.path.getmtime(GLAYOUT) if os.path.exists(GLAYOUT) else 0.0
        self.step("execute save-layout [--master]", ["execute", "save-layout", "--master"], before=mtime,
                  check=lambda b, a_: a_ > b)
        self.step("execute load-layout [--master --scope space]",
                  ["execute", "load-layout", "--master", "--scope", "space"], before=L,
                  check=lambda b, a_: leaves(a_) == leaves(b) and a_ is not None,
                  timeout=1.5)

    def phase_trace(self):
        rec = os.path.join(GOUT, "recording.trace")
        dump = os.path.join(GOUT, "flight-recorder.trace")
        self.vol(rec, "<PATH>")
        self.vol(dump, "<PATH>")

        def size(p):
            return os.path.getsize(p) if os.path.exists(p) else -1
        self.step("execute trace start", ["execute", "trace", "start", rec], before=lambda: size(rec),
                  check=lambda b, a: a > 0)
        self.cli(["execute", "layout", "balance"])
        settled = size(rec)
        self.step("execute trace stop", ["execute", "trace", "stop"], before=lambda: size(rec),
                  check=lambda b, a: a >= settled)
        stopped = size(rec)
        self.cli(["execute", "layout", "balance"])
        self.focus(self.W[1], quiet=True)
        time.sleep(0.5)
        if size(rec) != stopped:
            self.steps["execute trace stop"]["effect"] = {"observed": False}
            self.notes.append("the recording kept growing after `trace stop`")

        def dump_lines():
            if not os.path.exists(dump):
                return 0
            with open(dump, errors="replace") as fh:
                return sum(1 for line in fh if line.startswith(("Act ", "Ev ")))
        self.step("execute trace dump", ["execute", "trace", "dump", dump], before=dump_lines,
                  check=lambda b, a: a > 0, timeout=8.0)

    def phase_server(self):
        """Invalid input the client lets through: what rift itself says.

        Unlike the read-only cases these go to the guest's rift, because they
        have to: each is chosen so that accepting it changes nothing, and the
        two queries that do change something (they create a workspace for a
        desktop that does not exist) are cleared by the restart at the end.
        """
        def metrics_ws():
            m = self.q("metrics") or {}
            return m.get("workspaces")
        # Ids no desktop has ever had, fresh each run: asking about one that
        # an earlier run already asked about creates nothing the second time.
        nowhere = [str(random.randint(10 ** 9, 2 * 10 ** 9)) for _ in range(2)]
        for n in nowhere:
            self.vol(n, "<UNKNOWN_SPACE>")
        cases = [
            ("execute workspace switch: unknown index", ["execute", "workspace", "switch", "999"]),
            ("execute workspace move-window: unknown index", ["execute", "workspace", "move-window", "999"]),
            ("execute window focus: unknown --window-id",
             ["execute", "window", "focus", "--window-id", '{"pid":1,"idx":999999}']),
            ("execute window close: unknown --window-id", ["execute", "window", "close", "--window-id", "4000000000"]),
            ("execute layout swap-windows: unknown ids",
             ["execute", "layout", "swap-windows", '{"pid":1,"idx":999998}', '{"pid":1,"idx":999999}']),
            ("execute display focus: unknown index", ["execute", "display", "focus", "--index", "99"]),
            ("execute display focus: unknown uuid",
             ["execute", "display", "focus", "--uuid", "00000000-0000-0000-0000-000000000000"]),
            ("execute display move-mouse-to-index: unknown index", ["execute", "display", "move-mouse-to-index", "99"]),
            ("execute display move-mouse-to-uuid: unknown uuid",
             ["execute", "display", "move-mouse-to-uuid", "00000000-0000-0000-0000-000000000000"]),
            ("execute display move-window: unknown index", ["execute", "display", "move-window", "--index", "99"]),
            ("execute space switch-to: unknown index", ["execute", "space", "switch-to", "99"]),
            ("execute space move-window: unknown index", ["execute", "space", "move-window", "99"]),
            ("execute config set-animation-duration: out of range", ["execute", "config", "set-animation-duration", "99"]),
            ("execute config set-animation-fps: out of range", ["execute", "config", "set-animation-fps", "999"]),
            ("execute config set-stack-offset: out of range", ["execute", "config", "set-stack-offset", "999"]),
            ("execute config set-stack-default-orientation: unknown value",
             ["execute", "config", "set-stack-default-orientation", "diagonal"]),
            ("execute config set: unknown key", ["execute", "config", "set", "settings.no_such_key", "1"]),
            ("execute config set: wrong type", ["execute", "config", "set", "settings.animate", '"yes"']),
            ("execute config set-workspace-names: too many",
             ["execute", "config", "set-workspace-names"] + ["n%d" % i for i in range(33)]),
            ("query workspaces: unknown space id", ["query", "workspaces", "--space-id", nowhere[0]]),
            ("query workspace-layout: unknown space id", ["query", "workspace-layout", "--space-id", nowhere[1]]),
        ]
        self.focus(self.W[0], quiet=True)
        cfg_before = self.config()
        for cid, args in cases:
            self.drain()
            self.label = cid
            ws_before = metrics_ws()
            rc, so, se = self.cli(args)
            time.sleep(0.2)
            kinds = self.drain(quiet=0.3, cap=1.5)
            r = {"argv": self.norm_argv(args), "exit": rc, "stage": classify(rc, so, se),
                 "stderr": describe_stderr(se, self.volatile), "stdout": describe_stdout(so, None, self.volatile),
                 "events": sorted({k for k in kinds if k})}
            ws_after = metrics_ws()
            if ws_before is not None and ws_after is not None and ws_after != ws_before:
                r["side_effect"] = "created %d workspace(s)" % (ws_after - ws_before)
            argv = r.pop("argv")
            self.server[cid] = {"argv": argv, "rift-cli": r}
            say("  %-58s exit=%-3d %s" % (cid, rc, r.get("side_effect", "")))
            if not self.rift_alive():
                r["rift_died"] = True
                self.problem("rift died after `%s`; restarted it and skipped the rest of the run" % " ".join(argv))
                self.revive()
                return
        if self.config() != cfg_before:
            self.problem("RESTORE FAILED: an out-of-range config value was applied: %s"
                         % ", ".join(config_diff(cfg_before, self.config())[:8]))
        self.label = "(between steps)"
        self.focus(self.W[0], quiet=True)

    def phase_title(self):
        """window_title_changed has no CLI command behind it. Renaming an open
        document makes TextEdit retitle its window, which is the event."""
        src = os.path.join(DOCS, "cli-contract-%d.txt" % N_TILED)
        dst = os.path.join(DOCS, "cli-contract-%d-renamed.txt" % N_TILED)
        self.drain()
        self.label = "(document renamed)"
        os.rename(src, dst)
        got = self.wait(lambda: "window_title_changed" in self.drain(), 8.0, 0.4) or any(
            e.get("type") == "window_title_changed" for _, e in self.events)
        if not got:
            self.notes.append("renaming an open document produced no window_title_changed within 8 s")
        self.label = "(between steps)"

    def phase_subscribe(self):
        if "subscribe cli" in self.steps:
            self.step("subscribe list-cli", ["subscribe", "list-cli"], form="subscribe list-cli",
                      before=self.q_list_cli,
                      check=lambda b, a: any(s.get("command", "").endswith("cli-sub.sh")
                                             for s in (a or {}).get("cli_subscriptions", [])))
            self.step("subscribe unsub-cli", ["subscribe", "unsub-cli", "*"], form="subscribe unsub-cli",
                      before=self.q_list_cli,
                      check=lambda b, a: (a or {}).get("total_count") == (b or {}).get("total_count", 0) - 1)
        seen = len(self.events)
        self.step("subscribe unsub-mach", ["subscribe", "unsub-mach", "*"], form="subscribe unsub-mach",
                  noop="a fresh client has no subscription to drop; the running subscriber is checked below")
        self.focus(self.W[1], quiet=True)
        self.cli(["execute", "layout", "balance"])
        self.wait(lambda: self.drain() or len(self.events) > seen, 3.0)
        self.steps["subscribe unsub-mach"]["background_subscriber_unaffected"] = len(self.events) > seen

    def phase_close(self):
        def present():
            return any(w.get("window_server_id") == self.wsid[self.F] for w in self.my_windows())
        # Focused first: the close makes the window key and posts Command-W
        # to its app straight after, and a key change still in flight sends
        # the keystroke to whichever of the app's windows was key before.
        self.focus(self.F)
        self.step("execute window close [--window-id]",
                  ["execute", "window", "close", "--window-id", str(self.wsid[self.F])],
                  before=present, check=lambda b, a: b and not a, timeout=6.0)

    def phase_output(self):
        """Commands whose only effect is a printout in rift's own stdout."""
        def tail():
            return os.path.getsize(self.rift_out) if os.path.exists(self.rift_out) else 0

        def wrote(marker):
            def check(b, a):
                if a <= b:
                    return False
                with open(self.rift_out, errors="replace") as fh:
                    fh.seek(b)
                    return marker(fh.read())
            return check
        self.focus(self.W[0], quiet=True)
        self.step("execute debug", ["execute", "debug"], before=tail, check=wrote(lambda t: "Tree" in t))
        self.step("execute serialize", ["execute", "serialize"], before=tail,
                  check=wrote(lambda t: "{" in t and "}" in t))
        self.step("execute show-timing", ["execute", "show-timing"], before=tail,
                  check=wrote(lambda t: "Histograms" in t))
        if self.cli(["query", "metrics"])[0] != 0:
            self.problem("rift stopped answering after the printout commands")

    def phase_exit(self):
        """save-and-exit, then rift back exactly the way chaos.restart_rift
        brings it back. Last, so nothing after it measures a fresh rift."""
        import chaos

        def running():
            return subprocess.run(["pgrep", "-f", os.path.join(GBIN, "rift") + "$"],
                                  capture_output=True).returncode == 0
        before = os.path.getmtime(GLAYOUT) if os.path.exists(GLAYOUT) else 0.0
        # rift exits without replying, and the client then waits for an
        # answer that never comes; it is given ten seconds (exit 124).
        self.step("execute save-and-exit", ["execute", "save-and-exit"], before=lambda: None,
                  check=lambda b, a: not running() and os.path.exists(GLAYOUT)
                  and os.path.getmtime(GLAYOUT) > before, timeout=4.0, expect_exit=124, cli_timeout=10,
                  exits_rift=True)
        chaos.restart_rift()
        if not self.wait(lambda: self.cli(["query", "metrics"])[0] == 0, 30.0, 1.0):
            self.problem("RESTORE FAILED: rift did not come back after save-and-exit")
            return
        now = run_bin("rift", ["--version"])[1].strip()
        if now != self.meta.get("rift_version"):
            self.problem("rift came back as %r, was %r" % (now, self.meta.get("rift_version")))

    # ---------------------------------------------------------- restoring

    def cleanup(self):
        self.label = "(restore)"
        if self.found:
            for uuid, d in self.found["displays"].items():
                want = [m for _, m, act in self.found["workspaces"].get(d["space"], []) if act]
                if d["space"] is None or not want or (self.lay(d["space"]) or {}).get("mode") == want[0]:
                    continue
                self.cli(["execute", "display", "focus", "--uuid", uuid])
                self.cli(["execute", "display", "move-mouse-to-uuid", uuid])
                time.sleep(0.5)
                self.cli(["execute", "workspace", "set-layout", want[0]])
                self.wait(lambda s=d["space"], m=want[0]: (self.lay(s) or {}).get("mode") == m, 3.0)
        before = (self.found or {}).get("cli_subs") or {}
        now = self.q_list_cli() or {}
        if now.get("total_count", 0) > before.get("total_count", 0):
            self.cli(["subscribe", "unsub-cli", "*"])
        if self.S is not None:
            for w in self.my_windows():
                key, wsid = wkey(w.get("id")), w.get("window_server_id")
                self.focus(key, quiet=True)
                self.cli(["execute", "window", "close", "--window-id", str(wsid)])
                self.wait(lambda wsid=wsid: all(x.get("window_server_id") != wsid for x in self.my_windows()), 3.0)
        # Quit TextEdit if it was not running before, or if every window it
        # still has is one of the harness's: a Command-W that raced a key
        # change can leave one behind, and killing an app that holds nothing
        # of anyone else's costs nothing.
        running = subprocess.run(["pgrep", "-x", "TextEdit"], capture_output=True).returncode == 0
        theirs = [w for w in self.windows_of("TextEdit") if w.get("window_server_id") not in set(self.wsid.values())]
        if running and (not (self.found or {}).get("apps", {}).get("TextEdit") or not theirs):
            subprocess.run(["killall", "TextEdit"], capture_output=True)
            self.wait(lambda: not self.my_windows(), 8.0, 0.5)
        try:
            for name in os.listdir(DOCS):
                os.remove(os.path.join(DOCS, name))
        except OSError:
            pass

    def phase_teardown(self):
        """Destroy the desktop the run made, once nothing is on it."""
        if self.made is None or self.main is None:
            return
        uuid = self.main["uuid"]
        if self.made not in ((self.main_now() or {}).get("space_ids") or []):
            self.problem("the desktop the run made is already gone")
            return
        if self.shown(uuid) != self.made:
            gi = self.global_index(self.made)
            if gi:
                self.cli(["execute", "space", "switch-to", str(gi)])
            self.wait(lambda: self.shown(uuid) == self.made, 6.0)
        if self.shown(uuid) != self.made:
            self.problem("could not show desktop %s to destroy it; left for vm-ab's prune" % self.made)
            return
        if self.wins(self.made):
            self.problem("desktop %s still holds windows; not destroying it" % self.made)
            return
        self.cli(["execute", "display", "move-mouse-to-uuid", uuid])
        self.step("execute space destroy", ["execute", "space", "destroy"],
                  before=lambda: list((self.main_now() or {}).get("space_ids") or []),
                  check=lambda b, a: self.made not in a, timeout=6.0)
        if self.made in ((self.main_now() or {}).get("space_ids") or []):
            self.problem("RESTORE FAILED: desktop %s the run made was not destroyed" % self.made)

    def restore_displays(self):
        """Every display back on the desktop it showed at the start."""
        if not self.found:
            return
        for uuid, d in self.found["displays"].items():
            if d["space"] is not None and self.shown(uuid) != d["space"]:
                gi = self.global_index(d["space"])
                if gi:
                    self.cli(["execute", "space", "switch-to", str(gi)])
                    self.wait(lambda u=uuid, s=d["space"]: self.shown(u) == s, 6.0)

    def windows_of(self, app):
        out, seen = [], set()
        for d in self.displays():
            for x in (d.get("space_ids") or []) + ([d["space"]] if d.get("space") is not None else []):
                if x not in seen:
                    seen.add(x)
                    out.extend(w for w in self.wins(x) if w.get("app_name") == app)
        return out

    def my_windows(self):
        """The harness's windows wherever they are, hidden desktops included
        (`query windows --space-id` creates nothing, unlike the workspace
        queries)."""
        mine = set(self.wsid.values())
        out = []
        seen = set()
        for d in self.displays():
            for x in (d.get("space_ids") or []) + ([d["space"]] if d.get("space") is not None else []):
                if x in seen:
                    continue
                seen.add(x)
                out.extend(w for w in self.wins(x) if w.get("window_server_id") in mine)
        return out

    def verify_restored(self, parts=("state", "activation")):
        """Fail loudly on anything not put back.

        "state" is checked before save-and-exit, because the restart that
        follows it starts a fresh layout by design (chaos.restart_rift drops
        layout.ron): workspaces and modes are judged before it. Desktop
        activation lives only in rift's memory, so it is judged after it.
        """
        if not self.found:
            return
        if "activation" in parts:
            ids = self.active_ids()
            for uuid, d in self.found["displays"].items():
                if ids.get(uuid) != d["active"]:
                    self.problem("RESTORE FAILED: active desktops on %s are %s, were %s"
                                 % (norm_text(uuid), ids.get(uuid), d["active"]))
        if "state" not in parts:
            cfg = self.config()
            if cfg != self.found["config"]:
                self.problem("RESTORE FAILED: after the restart the runtime config differs at %s"
                             % ", ".join(config_diff(self.found["config"], cfg)[:8]))
            for uuid, d in self.found["displays"].items():
                if self.shown(uuid) != d["space"]:
                    self.problem("RESTORE FAILED: after the restart display %s shows desktop %s, showed %s"
                                 % (norm_text(uuid), self.shown(uuid), d["space"]))
            return
        left = self.my_windows()
        if left:
            self.problem("RESTORE FAILED: %d test window(s) still open" % len(left))
        cfg = self.config()
        if cfg != self.found["config"]:
            self.problem("RESTORE FAILED: runtime config differs from the start at %s"
                         % ", ".join(config_diff(self.found["config"], cfg)[:8]))
        subs = self.q_list_cli()
        if subs != self.found["cli_subs"]:
            self.problem("RESTORE FAILED: CLI subscriptions %s, were %s" % (subs, self.found["cli_subs"]))
        for uuid, d in self.found["displays"].items():
            if self.shown(uuid) != d["space"]:
                self.problem("RESTORE FAILED: display %s shows desktop %s, showed %s"
                             % (norm_text(uuid), self.shown(uuid), d["space"]))
        for s, wl in self.found["workspaces"].items():
            now = [(w.get("name"), w.get("layout_mode"), w.get("is_active"))
                   for w in self.q("workspace-layout", "--space-id", str(s)) or []]
            if now != wl:
                self.problem("RESTORE FAILED: workspaces on desktop %s are %s, were %s" % (s, now, wl))
        if os.path.exists(os.path.join(GJOURNAL, "journal.json")):
            self.problem("RESTORE FAILED: the config.toml journal is still in %s" % GJOURNAL)
        with open(GCONFIG, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != self.config_sha:
                self.problem("RESTORE FAILED: %s is not the file found at the start" % GCONFIG)

    def finish(self):
        out = {"token": self.token, "collect": getattr(self, "collected", None),
               "meta": getattr(self, "meta", None), "problems": self.problems,
               "notes": self.notes, "steps": self.steps, "server": self.server,
               "queries": {}, "events": self.event_summary()}
        for name, slot in self.samples.items():
            out["queries"][name] = {"form": slot["form"], "exits": sorted(slot["exits"]),
                                    "shape": form_shape(slot["form"], slot["values"])}
        with open(os.path.join(GOUT, "exercise.json"), "w") as fh:
            fh.write(json.dumps(out, sort_keys=True))
        say("")
        for n in self.notes:
            say("  note: " + n)
        if self.problems:
            say("EXERCISE: %d problem(s):" % len(self.problems))
            for p in self.problems:
                say("  " + p)
            return 1
        say("EXERCISE: complete, %d steps, %d server-side cases, guest restored" % (len(self.steps), len(self.server)))
        return 0

    def event_summary(self):
        by_kind, by_label = {}, {}
        for label, ev in self.events:
            k = ev.get("type")
            by_kind.setdefault(k, []).append(ev)
            if not label.startswith("("):
                by_label.setdefault(label, set()).add(k)
        cli_env, cli_payloads = {}, {}
        try:
            names = sorted(os.listdir(self.cli_sub_dir))
        except OSError:
            names = []
        for name in names:
            try:
                with open(os.path.join(self.cli_sub_dir, name), errors="replace") as fh:
                    env_line, _, payload = fh.read().partition("\n")
                ev = json.loads(payload.strip())
            except (OSError, ValueError):
                continue
            k = ev.get("type")
            cli_payloads.setdefault(k, []).append(ev)
            cli_env.setdefault(k, []).append(set(env_line.split()))
        focused_only = getattr(self, "focused_only", [])
        out = {
            "kinds": sorted(k for k in by_kind if k),
            "shapes": {k: shape_of_many(v) for k, v in by_kind.items() if k},
            "by_command": {label: sorted(k for k in kinds if k) for label, kinds in by_label.items()},
            "cli_subscription": {
                "kinds": sorted(k for k in cli_payloads if k),
                "env_always": {k: sorted(set.intersection(*v)) for k, v in cli_env.items() if k and v},
                "env_sometimes": {k: sorted(set.union(*v) - set.intersection(*v)) for k, v in cli_env.items()
                                  if k and v and set.union(*v) != set.intersection(*v)},
                "payload_matches_mach": {k: sorted(shape_of_many(v)) == sorted(shape_of_many(by_kind.get(k, [])))
                                         for k, v in cli_payloads.items() if k and k in by_kind},
            },
            "filtered_subscription": {
                "kinds": sorted({e.get("type") for e in focused_only}),
                "received": bool(focused_only),
            },
            "subscriber_alive_at_end": getattr(self, "tap_alive_at_end", None),
        }
        return out


def config_diff(a, b, path=""):
    """Dotted keys where two config documents differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out.extend(config_diff(a.get(k), b.get(k), (path + "." + k) if path else k))
        return out
    return [] if a == b else [path or "(root)"]


def guest_exercise(token, only, debug=False):
    """The read-only collection first, under the same lock, so the help,
    invalid input and read-only shapes of a full run describe the same guest
    as the exercise -- not whatever another harness was doing a minute
    earlier."""
    os.makedirs(GOUT, exist_ok=True)
    sys.path.insert(0, HERE)
    say("read-only collection...")
    collected = collect_all()
    ex = Exercise(token, only, debug)
    ex.collected = collected
    return ex.run()


# ======================================================== protocol (source)
#
# The response and request types in crates/rift-protocol, read from source on
# the host. Two uses: the baseline says which observed fields the protocol
# documents and which the server adds on its own, and the wire vocabulary
# (every request, command and event variant) is compared between the source
# at baseline time and the source at check time -- which is where upstream's
# changed commands.rs shows up before a single command is run.

PROTOCOL_SOURCES = ["crates/rift-protocol/src/queries.rs", "crates/rift-protocol/src/events.rs",
                    "crates/rift-protocol/src/layout.rs", "crates/rift-protocol/src/selectors.rs",
                    "crates/rift-protocol/src/transport.rs", "crates/rift-protocol/src/commands.rs",
                    "src/status.rs"]
RESPONSE_TYPES = {
    "query displays": "Vec<DisplayData>",
    "query windows": "Vec<WindowData>",
    "query window": "WindowData",
    "query workspaces": "Vec<WorkspaceData>",
    "query workspace-layout": "Vec<WorkspaceLayoutData>",
    "query applications": "Vec<ApplicationData>",
    "query layout": "LayoutStateData",
    "status": "Report",
}
UNDOCUMENTED_FORMS = {
    "query metrics": "built ad hoc with json!() in src/actor/reactor/query.rs",
    "config get": "the Config struct in src/common/config.rs, not a protocol type",
    "subscribe list-cli": "built ad hoc with json!() in src/ipc/subscriptions.rs",
}
VOCAB_ENUMS = ["RiftRequest", "RiftResponse", "RiftCommand", "LayoutCommand", "ReactorCommand", "ConfigCommand",
               "MetricsCommand", "EventKind", "RiftEvent", "LayoutMode", "LayoutKind", "Direction",
               "ContainerNodeType", "RestoreScope", "RestoreSource", "AnimationEasing"]


def _balanced(src, pos, open_ch, close_ch):
    depth = 0
    for i in range(pos, len(src)):
        if src[i] == open_ch:
            depth += 1
        elif src[i] == close_ch:
            depth -= 1
            if depth == 0:
                return src[pos + 1:i]
    return src[pos + 1:]


def _split_top(body):
    parts, depth, cur = [], 0, []
    for ch in body:
        if ch in "<({[":
            depth += 1
        elif ch in ">)}]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


def _serde(attrs):
    out = {}
    for inner in re.findall(r"#\[serde\(([^\]]*)\)\]", attrs):
        for k, v in re.findall(r'(\w+)\s*=\s*"([^"]*)"', inner):
            out.setdefault(k, v)
        stripped = re.sub(r'\w+\s*=\s*"[^"]*"', "", inner)
        for bare in re.findall(r"\b([a-z_]+)\b", stripped):
            out[bare] = True
    return out


def rust_items(paths):
    items = {}
    for rel in paths:
        path = os.path.join(REPO, rel)
        if not os.path.exists(path):
            continue
        with open(path) as fh:
            src = fh.read()
        src = re.sub(r"(?s)#\[cfg\(test\)\]\s*mod\s+tests\s*\{.*", "", src)
        src = re.sub(r"//[^\n]*", "", src)
        for m in re.finditer(r"((?:#\[[^\]]*\]\s*)*)pub\s+(struct|enum)\s+(\w+)\s*(?:<[^>{]*>)?\s*", src):
            pos = m.end()
            while pos < len(src) and src[pos] not in "{(;":
                pos += 1
            ch = src[pos] if pos < len(src) else ";"
            body = _balanced(src, pos, "{", "}") if ch == "{" else (_balanced(src, pos, "(", ")") if ch == "(" else "")
            items[m.group(3)] = {"kind": m.group(2), "serde": _serde(m.group(1)), "body": body,
                                 "tuple": ch == "(", "file": rel}
    return items


def _lead_attrs(chunk):
    """A field's or variant's leading attributes, and what follows them.

    An attribute ends at its own closing bracket, with nested brackets and
    string literals skipped: upstream's `#[command(sample = "vec![..]")]`
    holds a `]` of its own, and a pattern that stopped at the first one lost
    the variant after it, which then read as removed from the protocol."""
    i, n, attrs = 0, len(chunk), []
    while True:
        while i < n and chunk[i].isspace():
            i += 1
        if not chunk.startswith("#[", i):
            break
        j, depth, in_str = i + 1, 0, False
        while j < n:
            c = chunk[j]
            if in_str:
                if c == "\\":
                    j += 2
                    continue
                in_str = c != '"'
            elif c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        attrs.append(chunk[i:j + 1])
        i = j + 1
    return "".join(attrs), chunk[i:].strip()


def _fields(body):
    out = []
    for chunk in _split_top(body):
        attrs, rest = _lead_attrs(chunk)
        rest = re.sub(r"^pub(\([^)]*\))?\s+", "", rest)
        if ":" not in rest:
            continue
        name, _, ty = rest.partition(":")
        out.append((name.strip(), ty.strip(), _serde(attrs)))
    return out


def _variants(body):
    out = []
    for chunk in _split_top(body):
        attrs, rest = _lead_attrs(chunk)
        m = re.match(r"(\w+)\s*(.*)$", rest, re.S)
        if not m:
            continue
        name, tail = m.group(1), m.group(2).strip()
        if tail.startswith("{"):
            out.append((name, "struct", _fields(_balanced(tail, 0, "{", "}")), _serde(attrs)))
        elif tail.startswith("("):
            inner = _balanced(tail, 0, "(", ")")
            out.append((name, "tuple", [re.sub(r"#\[[^\]]*\]", "", t).strip() for t in _split_top(inner)],
                        _serde(attrs)))
        else:
            out.append((name, "unit", None, _serde(attrs)))
    return out


def _rename(name, rule):
    if rule == "snake_case":
        return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    if rule == "lowercase":
        return name.lower()
    return name


PRIMS = {"String": "str", "str": "str", "PathBuf": "str", "bool": "bool", "f32": "float", "f64": "float"}
for _t in ("i8", "i16", "i32", "i64", "u8", "u16", "u32", "u64", "usize", "isize", "pid_t"):
    PRIMS[_t] = "int"


def _ty(t):
    t = re.sub(r"\s+", "", t)
    t = re.sub(r"^&('static)?", "", t)
    for wrapper, kind in (("Option", "option"), ("Vec", "vec"), ("Box", "box")):
        m = re.match(r"^(?:[\w:]*::)?%s<(.*)>$" % wrapper, t)
        if m:
            return (kind, m.group(1))
    m = re.match(r"^(?:[\w:]*::)?(?:HashMap|BTreeMap)<(.*)>$", t)
    if m:
        return ("map", _split_top(m.group(1))[-1])
    base = t.split("::")[-1]
    if base in PRIMS:
        return ("prim", PRIMS[base])
    if base == "Value":
        return ("any", None)
    return ("named", base)


def doc_shape(items, ty, path="$", out=None, stack=()):
    """The flat shape a Rust type serializes to, as the protocol declares it."""
    if out is None:
        out = {}

    def add(p, kind, values=None, optional=False):
        e = out.setdefault(p, {"types": set(), "values": set(), "optional": False})
        e["types"].add(kind)
        if values:
            e["values"].update(values)
        if optional:
            e["optional"] = True
    kind, inner = _ty(ty)
    if kind == "option":
        add(path, "null")
        return doc_shape(items, inner, path, out, stack)
    if kind == "box":
        return doc_shape(items, inner, path, out, stack)
    if kind == "vec":
        add(path, "array")
        return doc_shape(items, inner, item_path(path), out, stack)
    if kind == "map":
        add(path, "object")
        out[path]["dynamic"] = True
        return doc_shape(items, inner, path + "{*}", out, stack)
    if kind == "prim":
        add(path, inner)
        return out
    if kind == "any":
        add(path, "any")
        return out
    item = items.get(inner)
    if item is None or (inner, path) in stack:
        if item is None:
            add(path, "any")
        return out
    stack = stack + ((inner, path),)
    serde = item["serde"]
    if item["kind"] == "struct":
        if item["tuple"]:
            inner_types = _split_top(item["body"])
            if serde.get("transparent") and len(inner_types) == 1:
                return doc_shape(items, inner_types[0], path, out, stack)
            add(path, "array")
            return out
        add(path, "object")
        for fname, fty, fserde in _fields(item["body"]):
            if fserde.get("skip") or fserde.get("skip_serializing"):
                continue
            if fserde.get("flatten"):
                doc_shape(items, fty, path, out, stack)
                continue
            wire = fserde.get("rename") or _rename(fname, serde.get("rename_all"))
            cp = child_path(path, wire)
            doc_shape(items, fty, cp, out, stack)
            if "skip_serializing_if" in fserde:
                out[cp]["optional"] = True
        return out
    variants = _variants(item["body"])
    rule = serde.get("rename_all")
    if all(v[1] == "unit" for v in variants) and not serde.get("tag") and not serde.get("untagged"):
        add(path, "str", values=[v[3].get("rename") or _rename(v[0], rule) for v in variants])
        return out
    if serde.get("untagged"):
        for name, vkind, payload, vserde in variants:
            if vkind == "struct":
                add(path, "object")
                for fname, fty, fserde in payload:
                    doc_shape(items, fty, child_path(path, fserde.get("rename") or fname), out, stack)
            elif vkind == "tuple" and len(payload) == 1:
                doc_shape(items, payload[0], path, out, stack)
        return out
    add(path, "object")
    return out


def event_doc_shapes(items):
    out = {}
    ev = items.get("RiftEvent")
    if not ev:
        return out
    tag = ev["serde"].get("tag", "type")
    for name, vkind, payload, vserde in _variants(ev["body"]):
        wire = vserde.get("rename") or _rename(name, ev["serde"].get("rename_all"))
        shape = {"$": {"types": {"object"}, "values": set(), "optional": False},
                 "$." + tag: {"types": {"str"}, "values": {wire}, "optional": False}}
        for fname, fty, fserde in payload or []:
            doc_shape(items, fty, child_path("$", fserde.get("rename") or fname), shape)
        out[wire] = shape
    return out


def vocabulary(items):
    out = {}
    for name in VOCAB_ENUMS:
        item = items.get(name)
        if not item or item["kind"] != "enum":
            out[name] = None
            continue
        rule = item["serde"].get("rename_all")
        variants = {}
        for vname, vkind, payload, vserde in _variants(item["body"]):
            wire = vserde.get("rename") or _rename(vname, rule)
            if vkind == "struct":
                sig = "{%s}" % ", ".join(sorted((f[2].get("rename") or f[0]) + ": " + re.sub(r"\s+", "", f[1])
                                                for f in payload))
            elif vkind == "tuple":
                sig = "(%s)" % ", ".join(re.sub(r"\s+", "", t) for t in payload)
            else:
                sig = ""
            variants[wire] = sig
        out[name] = variants
    return out


def jsonable_doc(shape):
    return {p: {"types": sorted(e["types"]), "values": sorted(e["values"]),
                "optional": bool(e.get("optional")), "dynamic": bool(e.get("dynamic"))}
            for p, e in shape.items()}


def host_protocol():
    items = rust_items(PROTOCOL_SOURCES)
    try:
        head = subprocess.run(["git", "-C", REPO, "rev-parse", "--short=12", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", REPO, "status", "--porcelain", "--", "crates/rift-protocol"],
                               capture_output=True, text=True).stdout.strip() != ""
    except OSError:
        head, dirty = None, None
    return {
        "source": {"commit": head, "dirty": dirty},
        "responses": {form: jsonable_doc(doc_shape(items, ty)) for form, ty in RESPONSE_TYPES.items()},
        "events": {k: jsonable_doc(v) for k, v in event_doc_shapes(items).items()},
        "vocabulary": vocabulary(items),
        "undocumented": UNDOCUMENTED_FORMS,
    }


def xref(doc, observed):
    """Which observed paths the protocol declares, and where they disagree."""
    out = {"extra": [], "unobserved": [], "type_mismatch": [], "value_mismatch": []}
    for p in sorted(observed):
        if p not in doc:
            par = parent_path(p)
            if par is None or par in doc:
                out["extra"].append(p)
            continue
        d, e = doc[p], observed[p]
        if "any" in d["types"]:
            continue
        bad = set(e.get("types", [])) - set(d["types"])
        if bad:
            out["type_mismatch"].append("%s: observed %s, declared %s"
                                        % (p, fmt_types(sorted(e["types"])), fmt_types(sorted(d["types"]))))
        if d.get("values") and e.get("values"):
            odd = sorted(set(e["values"]) - set(d["values"]))
            if odd:
                out["value_mismatch"].append("%s: %s not among %s" % (p, odd, d["values"]))
    for p in sorted(doc):
        par = parent_path(p)
        if p not in observed and (par is None or par in observed) and "any" not in doc[p]["types"]:
            out["unobserved"].append(p)
    return out


def compare_vocab(base, cur):
    out = []
    for enum in sorted(set(base or {}) | set(cur or {})):
        b, c = (base or {}).get(enum), (cur or {}).get(enum)
        if b is None and c is None:
            continue
        if b is None:
            out.append(finding(REV, "protocol", enum, "type appeared in the protocol source"))
            continue
        if c is None:
            out.append(finding(REG, "protocol", enum, "type no longer found in the protocol source"))
            continue
        for v in sorted(set(b) - set(c)):
            out.append(finding(REG, "protocol", enum, "variant `%s`%s removed" % (v, b[v])))
        for v in sorted(set(c) - set(b)):
            out.append(finding(REV, "protocol", enum, "new variant `%s`%s" % (v, c[v])))
        for v in sorted(set(b) & set(c)):
            if b[v] != c[v]:
                out.append(finding(REG, "protocol", enum, "variant `%s` changed: %s -> %s" % (v, b[v], c[v])))
    return out


def compare_doc(area, base, cur):
    """The declared shape of a response type, source against source."""
    out = []
    for p in sorted(set(base) - set(cur)):
        if parent_path(p) not in base or parent_path(p) in cur:
            out.append(finding(REG, area, "declared", "field `%s` (%s) no longer declared"
                               % (p, fmt_types(base[p]["types"]))))
    for p in sorted(set(cur) - set(base)):
        if parent_path(p) in base:
            out.append(finding(REV, area, "declared", "field `%s` (%s) newly declared" % (p, fmt_types(cur[p]["types"]))))
    for p in sorted(set(base) & set(cur)):
        if base[p]["types"] != cur[p]["types"]:
            out.append(finding(REG, area, "declared", "`%s` declared %s -> %s"
                               % (p, fmt_types(base[p]["types"]), fmt_types(cur[p]["types"]))))
        for v in sorted(set(base[p]["values"]) - set(cur[p]["values"])):
            out.append(finding(REG, area, "declared", "`%s` no longer declares the value %r" % (p, v)))
        for v in sorted(set(cur[p]["values"]) - set(base[p]["values"])):
            out.append(finding(REV, area, "declared", "`%s` now declares the value %r" % (p, v)))
    return out


# ============================================================ recordings
#
# A recording, fresh or loaded from a baseline, is the same dict of files.

FILES = ("meta.json", "help.json", "argv.json", "queries.json", "execute.json", "events.json", "protocol.json")


def build_recording(collected, exercise, protocol):
    meta = dict(collected["meta"])
    meta["exercise"] = exercise is not None
    rec = {
        "meta.json": meta,
        "help.json": {"trees": collected["help"], "versions": collected["versions"], "tty": collected["tty"]},
        "argv.json": {"static": collected["argv"], "live": collected["argv_live"],
                      "server": (exercise or {}).get("server", {})},
        "queries.json": {"static": collected["queries"], "exercise": (exercise or {}).get("queries", {})},
        "execute.json": {"steps": (exercise or {}).get("steps", {})},
        "events.json": (exercise or {}).get("events", {}),
        "protocol.json": protocol,
    }
    # Which observed fields the protocol declares, per query form.
    xr = {}
    for section in ("static", "exercise"):
        for name, probe in rec["queries.json"][section].items():
            form = probe.get("form")
            doc = protocol["responses"].get(form)
            if doc is not None and probe.get("shape"):
                xr.setdefault(form, []).append(probe["shape"])
    rec["protocol.json"] = dict(protocol)
    rec["protocol.json"]["xref"] = {form: xref(protocol["responses"][form], union_shapes(shapes))
                                    for form, shapes in sorted(xr.items())}
    ev = rec["events.json"].get("shapes") or {}
    rec["protocol.json"]["xref_events"] = {k: xref(protocol["events"].get(k, {}), union_shapes([v]))
                                           for k, v in sorted(ev.items())}
    execute = rec["execute.json"]
    trees = collected["help"].get("rift") or {}
    leaves_ = help_leaves(trees, "execute") + help_leaves(trees, "subscribe")
    done = {label.split(" [")[0] for label in execute["steps"]}
    execute["coverage"] = {
        "leaves": leaves_,
        "exercised": sorted(l for l in leaves_ if l in done),
        "not_exercised": sorted(l for l in leaves_ if l not in done and l not in EXEMPT),
        "exempt": EXEMPT,
    }
    return rec


def write_recording(rec, outdir):
    os.makedirs(outdir, exist_ok=True)
    for name in FILES:
        with open(os.path.join(outdir, name), "w") as fh:
            fh.write(jdump(rec[name]))


def load_recording(indir):
    rec = {}
    for name in FILES:
        with open(os.path.join(indir, name)) as fh:
            rec[name] = json.load(fh)
    return rec


def normalised(rec):
    """Round-trip through JSON, so sets and tuples compare like the files do."""
    return json.loads(json.dumps(rec, sort_keys=True))


# =============================================================== comparing

def compare_all(base, cur):
    out = []
    bh, ch = base["help.json"], cur["help.json"]
    out.extend(compare_help(bh["trees"], ch["trees"]))
    out.extend(help_parity(ch["trees"]))
    for binname in sorted(set(bh.get("versions", {})) | set(ch.get("versions", {}))):
        if bh.get("versions", {}).get(binname) != ch.get("versions", {}).get(binname):
            out.append(finding(REG, "help", binname, "`--version` %s -> %s"
                               % (bh["versions"].get(binname), ch["versions"].get(binname))))
    for binname in sorted(set(bh.get("tty", {})) & set(ch.get("tty", {}))):
        for key in sorted(bh["tty"][binname]):
            if bh["tty"][binname].get(key) != ch["tty"][binname].get(key):
                out.append(finding(REG, "help", binname, "%s: %s -> %s" % (key, bh["tty"][binname][key],
                                                                         ch["tty"][binname].get(key))))
    ba, ca = base["argv.json"], cur["argv.json"]
    out.extend(compare_argv("argv", ba["static"], ca["static"]))
    out.extend(argv_parity(ca["static"]))
    out.extend(compare_argv("argv-live", ba["live"], ca["live"]))
    out.extend(argv_parity(ca["live"]))
    if ba.get("server") and ca.get("server"):
        out.extend(compare_argv("argv-server", ba["server"], ca["server"]))
        for cid, entry in sorted(ca["server"].items()):
            b = (ba["server"].get(cid) or {}).get("rift-cli") or {}
            c = entry.get("rift-cli") or {}
            if b.get("side_effect") != c.get("side_effect"):
                out.append(finding(REV, "argv-server", cid, "side effect %r -> %r"
                                   % (b.get("side_effect"), c.get("side_effect"))))
            if c.get("rift_died") and not b.get("rift_died"):
                out.append(finding(REG, "argv-server", cid, "this invalid input now crashes rift"))
    bq, cq = base["queries.json"], cur["queries.json"]
    out.extend(compare_queries(bq, cq, cur["protocol.json"]))
    if base["execute.json"].get("steps") and cur["execute.json"].get("steps"):
        out.extend(compare_steps(base["execute.json"], cur["execute.json"]))
        out.extend(compare_events(base["events.json"], cur["events.json"]))
    elif base["execute.json"].get("steps") and not cur["execute.json"].get("steps"):
        out.append(finding(REV, "execute", "exercise", "not run this time (--static); execute, events and "
                                                        "controlled query shapes were not compared"))
    bp, cp = base["protocol.json"], cur["protocol.json"]
    out.extend(compare_vocab(bp.get("vocabulary"), cp.get("vocabulary")))
    for form in sorted(set(bp.get("responses", {})) | set(cp.get("responses", {}))):
        out.extend(compare_doc("protocol " + form, bp["responses"].get(form, {}), cp["responses"].get(form, {})))
    for kind in sorted(set(bp.get("events", {})) | set(cp.get("events", {}))):
        out.extend(compare_doc("protocol event " + kind, bp["events"].get(kind, {}), cp["events"].get(kind, {})))
    return out


def compare_queries(bq, cq, protocol):
    out = []
    docs = protocol.get("responses", {})
    # Controlled probes: strict, probe by probe.
    for name in sorted(set(bq.get("exercise", {})) | set(cq.get("exercise", {}))):
        b, c = bq.get("exercise", {}).get(name), cq.get("exercise", {}).get(name)
        if not cq.get("exercise"):
            break
        if b is None:
            out.append(finding(REV, "query", name, "new probe"))
            continue
        if c is None:
            out.append(finding(REG, "query", name, "probe not taken this time"))
            continue
        if b.get("exits") != c.get("exits"):
            out.append(finding(REG, "query", name, "exit status %s -> %s" % (b.get("exits"), c.get("exits"))))
        out.extend(compare_shapes("query", name, b.get("shape"), c.get("shape"), strict=True,
                                  doc=docs.get(b.get("form"))))
    # Read-only probes of an uncontrolled guest: exit status, and nothing
    # outside what the baseline ever saw for the same form.
    vocab = {}
    for section in ("static", "exercise"):
        for probe in bq.get(section, {}).values():
            if probe.get("shape"):
                vocab.setdefault(probe["form"], []).append(probe["shape"])
    for name in sorted(cq.get("static", {})):
        b, c = bq.get("static", {}).get(name), cq["static"][name]
        if b is None:
            out.append(finding(REV, "query", name, "new read-only probe"))
            continue
        if "rows" in b and b.get("rows") != c.get("rows"):
            out.append(finding(REG, "query", name, "status rows %s -> %s" % (b.get("rows"), c.get("rows"))))
        if "skipped" in c or "skipped" in b:
            continue
        if b.get("exits") != c.get("exits"):
            out.append(finding(REG, "query", name, "exit status %s -> %s" % (b.get("exits"), c.get("exits"))))
        if c.get("shape"):
            out.extend(compare_shapes("query", name + " (read-only)", union_shapes(vocab.get(c["form"], [])),
                                      c["shape"], strict=False, doc=docs.get(c.get("form"))))
    return dedupe(out)


def dedupe(found):
    seen, out = set(), []
    for f in found:
        key = (f["sev"], f["area"], f["msg"])
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def compare_steps(bx, cx):
    out = []
    bs, cs = bx["steps"], cx["steps"]
    for label in sorted(set(bs) | set(cs)):
        b, c = bs.get(label), cs.get(label)
        if b is None:
            out.append(finding(REV, "execute", label, "new variant exercised"))
            continue
        if c is None:
            out.append(finding(REG, "execute", label, "not exercised this time (argv was %s)" % " ".join(b["argv"])))
            continue
        if b["exit"] != c["exit"]:
            out.append(finding(REG, "execute", label, "exit %s -> %s (%r)" % (b["exit"], c["exit"], _said(c))))
        if b["success"] != c["success"]:
            out.append(finding(REG, "execute", label, "reported success %s -> %s" % (b["success"], c["success"])))
        bo, co = b.get("stdout", {}), c.get("stdout", {})
        if "shape" in bo and "shape" in co:
            out.extend(compare_shapes("execute", label, bo["shape"], co["shape"], strict=True))
        elif bo != co:
            out.append(finding(REG, "execute", label, "stdout %s -> %s" % (json.dumps(bo), json.dumps(co))))
        if _said(b) != _said(c) and b["exit"] == c["exit"]:
            out.append(finding(REV, "execute", label, "stderr %r -> %r" % (_said(b), _said(c))))
        be, ce = b.get("effect", {}), c.get("effect", {})
        if be.get("observed") is True and ce.get("observed") is not True:
            out.append(finding(REG, "execute", label, "had an observable effect, now none (%s)"
                               % (ce.get("noop") or "check failed")))
        elif be.get("observed") is not True and ce.get("observed") is True:
            out.append(finding(REV, "execute", label, "had no observable effect in the baseline, has one now"))
        elif be.get("noop") != ce.get("noop"):
            out.append(finding(REV, "execute", label, "documented no-op changed: %r -> %r"
                               % (be.get("noop"), ce.get("noop"))))
        if c.get("rift_died") and not b.get("rift_died"):
            out.append(finding(REG, "execute", label, "the command crashed rift (it was not running afterwards)"))
        for key in ("background_subscriber_unaffected",):
            if key in b and b.get(key) != c.get(key):
                out.append(finding(REG, "execute", label, "%s %s -> %s" % (key, b.get(key), c.get(key))))
        if b.get("windows_left_desktop") != c.get("windows_left_desktop"):
            out.append(finding(REV, "execute", label, "windows the window server took to another display: %s -> %s"
                               % (b.get("windows_left_desktop"), c.get("windows_left_desktop"))))
    bc, cc = bx.get("coverage", {}), cx.get("coverage", {})
    for leaf in sorted(set(cc.get("not_exercised", [])) - set(bc.get("not_exercised", []))):
        out.append(finding(REV, "execute", leaf, "subcommand in the help tree that the exercise does not run"))
    return out


def compare_events(be, ce):
    out = []
    bk, ck = set(be.get("kinds", [])), set(ce.get("kinds", []))
    for k in sorted(bk - ck):
        out.append(finding(REG, "events", k, "event kind no longer emitted during the exercise"))
    for k in sorted(ck - bk):
        out.append(finding(REV, "events", k, "new event kind emitted"))
    for k in sorted(bk & ck):
        out.extend(compare_shapes("events", k, be["shapes"].get(k), ce["shapes"].get(k), strict=True))
    bb, cb = be.get("by_command", {}), ce.get("by_command", {})
    for label in sorted(set(bb) & set(cb)):
        lost = sorted(set(bb[label]) - set(cb[label]))
        if lost:
            out.append(finding(REV, "events", label, "no longer followed by %s (now %s)" % (lost, cb[label])))
    bsub, csub = be.get("cli_subscription", {}), ce.get("cli_subscription", {})
    for k in sorted(set(bsub.get("kinds", [])) - set(csub.get("kinds", []))):
        out.append(finding(REG, "events", k, "no longer delivered to a `subscribe cli` command"))
    for k in sorted(set(bsub.get("env_always", {})) & set(csub.get("env_always", {}))):
        gone = sorted(set(bsub["env_always"][k]) - set(csub["env_always"][k]))
        new = sorted(set(csub["env_always"][k]) - set(bsub["env_always"][k]))
        if gone:
            out.append(finding(REG, "events", k, "`subscribe cli` environment lost %s" % gone))
        if new:
            out.append(finding(REV, "events", k, "`subscribe cli` environment gained %s" % new))
    for k, ok in sorted(csub.get("payload_matches_mach", {}).items()):
        if not ok and bsub.get("payload_matches_mach", {}).get(k, True):
            out.append(finding(REG, "events", k, "`subscribe cli` payload no longer has the `subscribe mach` shape"))
    bf, cf = be.get("filtered_subscription", {}), ce.get("filtered_subscription", {})
    if bf != cf:
        out.append(finding(REG, "events", "subscribe mach focused_window_changed",
                           "filtered subscription delivered %s, was %s" % (cf, bf)))
    if be.get("subscriber_alive_at_end") and not ce.get("subscriber_alive_at_end"):
        out.append(finding(REG, "events", "subscribe mach *", "the subscriber died during the exercise"))
    return out


# ================================================================ host side

def host_guest_python(mode, timeout=900):
    """This file, piped into the guest's python over SSH: read-only modes only."""
    if THIS is None or not os.path.exists(VM_SSH):
        sys.exit("run this on the host, from the rift checkout (scripts/vm-ssh not found)")
    with open(THIS) as fh:
        src = fh.read()
    r = subprocess.run([VM_SSH, "/usr/bin/python3 - " + mode], input=src, capture_output=True, text=True,
                       timeout=timeout)
    if r.returncode != 0:
        sys.exit("`%s` failed in the guest (exit %d):\n%s" % (mode, r.returncode, r.stderr[-3000:]))
    return json.loads(r.stdout)


def host_collect_static():
    return host_guest_python("--collect")


def gather(args):
    """(read-only collection, exercise result or None, vm-exec exit status).

    A full run takes the read-only collection inside the exercise's job, under
    the same lock, so every part of the recording describes one guest state.
    """
    if args.static:
        return host_collect_static(), None, 0
    ex, code = host_exercise(args.exercise_json, args.debug)
    collected = ex.pop("collect", None)
    if not collected:
        sys.exit("the exercise result carries no read-only collection")
    return collected, ex, code


def host_exercise(exercise_json, debug=False):
    if exercise_json:
        with open(exercise_json) as fh:
            return json.load(fh), 0
    token = "%016x" % random.getrandbits(64)
    env = dict(os.environ)
    env.setdefault("HX_LOCK_WAIT", "3600")
    say("exercise: waiting for the guest lock (HX_LOCK_WAIT=%s), then about five minutes" % env["HX_LOCK_WAIT"])
    code = subprocess.call([VM_EXEC, THIS, "--exercise", "--token", token] + (["--debug"] if debug else []),
                           env=env)
    r = subprocess.run([VM_SSH, "cat %s/exercise.json" % GOUT], capture_output=True, text=True, timeout=60)
    try:
        ex = json.loads(r.stdout)
    except ValueError:
        sys.exit("the exercise left no result (vm-exec exit %d)" % code)
    if ex.get("token") != token:
        sys.exit("the exercise result in the guest is not from this run (vm-exec exit %d)" % code)
    ex.pop("token", None)
    return ex, code


def print_versions(meta, label):
    say("%s: %s | %s | running %s | %d display(s) %s | macOS %s (%s)"
        % (label, meta.get("rift_version"), meta.get("rift_cli_version"), meta.get("running_version"),
           meta.get("display_count", 0), meta.get("displays"), meta.get("macos"), meta.get("macos_build")))


def version_dir(meta):
    v = meta.get("rift_version") or ""
    return v.split(" ", 1)[1] if " " in v else v


def guard_versions(meta):
    """The binary in the guest and the rift answering must be one build."""
    v = version_dir(meta)
    running = meta.get("running_version")
    if not v or not running or not v.startswith(running):
        sys.exit("refusing: ~/rift-harness/bin/rift is %r but the running rift reports %r; restart or "
                 "redeploy before recording" % (v, running))


def protocol_matches_guest(meta, protocol):
    m = re.search(r"\+([0-9a-f]{7,40})", version_dir(meta))
    if not m:
        return "the guest build carries no commit; protocol read from %s" % protocol["source"]["commit"]
    built = m.group(1)
    r = subprocess.run(["git", "-C", REPO, "diff", "--quiet", built, "--", "crates/rift-protocol", "src/status.rs"],
                       capture_output=True)
    if r.returncode == 0:
        return "protocol source identical to the guest build's %s" % built[:12]
    return ("WARNING: crates/rift-protocol differs between the guest build %s and this checkout; the declared "
            "shapes describe the checkout" % built[:12])


def summarize(rec):
    trees = rec["help.json"]["trees"]
    n_sub = {b: len(t) for b, t in trees.items()}
    qforms = sorted({p.get("form") for s in ("static", "exercise") for p in rec["queries.json"][s].values()})
    steps = rec["execute.json"].get("steps", {})
    leaves_ = {label.split(" [")[0] for label in steps}
    say("  help pages: %s" % ", ".join("%s %d" % kv for kv in sorted(n_sub.items())))
    say("  invalid invocations: %d static, %d live, %d server-side"
        % (len(rec["argv.json"]["static"]), len(rec["argv.json"]["live"]), len(rec["argv.json"]["server"])))
    say("  query forms: %d (%d probes)" % (len(qforms), sum(len(rec["queries.json"][s]) for s in ("static", "exercise"))))
    say("  execute/subscribe variants: %d leaves in %d steps" % (len(leaves_), len(steps)))
    ev = rec["events.json"]
    if ev:
        say("  event kinds: %s" % ", ".join(ev.get("kinds", [])))
    cov = rec["execute.json"].get("coverage", {})
    if cov.get("not_exercised"):
        say("  NOT EXERCISED: %s" % ", ".join(cov["not_exercised"]))
    no_effect = sorted(l for l, s in steps.items() if s.get("effect", {}).get("observed") is False)
    if no_effect:
        say("  no observable effect (recorded as such): %s" % "; ".join(no_effect))
    panics = sorted(cid for cid, e in rec["argv.json"]["static"].items()
                    if any((e.get(b) or {}).get("stage") == "panic" for b in ("rift", "rift-cli")))
    if panics:
        say("  client panics on bad input (recorded): %s" % "; ".join(panics))
    for form, x in sorted(rec["protocol.json"].get("xref", {}).items()):
        if x["extra"] or x["type_mismatch"] or x["value_mismatch"]:
            say("  %s vs protocol: extra %s, mismatched %s %s" % (form, x["extra"], x["type_mismatch"],
                                                                  x["value_mismatch"]))


def print_findings(found):
    regs = [f for f in found if f["sev"] == REG]
    revs = [f for f in found if f["sev"] == REV]
    for title, group in (("REGRESSION", regs), ("REVIEW", revs)):
        if not group:
            continue
        say("\n%s (%d)" % (title, len(group)))
        area = None
        for f in sorted(group, key=lambda f: (f["area"], f["subject"], f["msg"])):
            if f["area"] != area:
                area = f["area"]
                say("  [%s]" % area)
            say("    %s: %s" % (f["subject"], f["msg"]))
    say("\n%d regression(s), %d to review" % (len(regs), len(revs)))
    return regs


def newest_baseline():
    latest = os.path.join(BASELINES, "LATEST")
    if os.path.exists(latest):
        with open(latest) as fh:
            name = fh.read().strip()
        if name and os.path.isdir(os.path.join(BASELINES, name)):
            return os.path.join(BASELINES, name)
    sys.exit("no baseline recorded yet (%s is missing); run --baseline first" % latest)


def cmd_baseline(args):
    # Before the lock, only a real mismatch refuses: another harness may be
    # restarting rift this second. The reading under the lock is the one
    # that counts.
    early = host_guest_python("--meta", 120)
    if early.get("running_version"):
        guard_versions(early)
    collected, exercise, code = gather(args)
    meta = collected["meta"]
    print_versions(meta, "measured")
    guard_versions(meta)
    if exercise is not None and (code != 0 or exercise.get("problems")):
        say("\nrefusing to record: the exercise reported problems:")
        for p in exercise.get("problems", []):
            say("  " + p)
        return 1
    protocol = host_protocol()
    rec = normalised(build_recording(collected, exercise, protocol))
    say(protocol_matches_guest(meta, protocol))
    parity = help_parity(rec["help.json"]["trees"]) + argv_parity(rec["argv.json"]["static"])
    cov = rec["execute.json"]["coverage"]
    if exercise is not None and cov.get("not_exercised"):
        # A gap in the harness, not a property of the build: refuse to
        # record a baseline that silently stopped covering something.
        rejected = os.path.join(CHECK_OUT, version_dir(meta) + "-rejected")
        write_recording(rec, rejected)
        say("\nrefusing to record: execute/subscribe leaves the exercise did not run and EXEMPT does not "
            "explain: %s\n(the recording is in %s)" % (", ".join(cov["not_exercised"]), rejected))
        return 1
    outdir = os.path.join(BASELINES, version_dir(meta))
    write_recording(rec, outdir)
    with open(os.path.join(BASELINES, "LATEST"), "w") as fh:
        fh.write(version_dir(meta) + "\n")
    say("recorded %s" % os.path.relpath(outdir, REPO))
    summarize(rec)
    if parity:
        # Recorded all the same -- it is what this build does -- but loudly.
        say("\nrift and rift-cli disagree today:")
        print_findings(parity)
        return 1
    return 0


def refuse_display_change(meta, base_meta, args):
    if meta.get("displays") != base_meta.get("displays") and not args.allow_display_change:
        say("refusing to compare: the guest's displays are %s, the baseline's were %s (--allow-display-change "
            "to compare anyway)" % (meta.get("displays"), base_meta.get("displays")))
        return True
    return False


def cmd_check(args):
    against = args.against or newest_baseline()
    base = load_recording(against)
    print_versions(base["meta.json"], "baseline (%s)" % os.path.relpath(against, REPO))
    # Asked before the lock as well, but only as a warning: another harness
    # may have a display attached this minute. The reading under the lock is
    # the one that refuses.
    early = host_guest_python("--meta", 120)
    if early.get("displays") != base["meta.json"].get("displays"):
        say("note: the guest's displays are %s right now, the baseline's were %s; checking again under the lock"
            % (early.get("displays"), base["meta.json"].get("displays")))
    collected, exercise, code = gather(args)
    meta = collected["meta"]
    print_versions(meta, "measured")
    if refuse_display_change(meta, base["meta.json"], args):
        return 2
    protocol = host_protocol()
    say(protocol_matches_guest(meta, protocol))
    cur = normalised(build_recording(collected, exercise, protocol))
    out = os.path.join(CHECK_OUT, version_dir(meta))
    write_recording(cur, out)
    say("this run's recording: %s" % out)
    found = compare_all(base, cur)
    if exercise is not None:
        for p in exercise.get("problems", []):
            found.append(finding(REG, "exercise", "guest", p))
        if code != 0 and not exercise.get("problems"):
            found.append(finding(REG, "exercise", "guest", "vm-exec exited %d" % code))
    regs = print_findings(found)
    return 1 if regs else 0


# ------------------------------------------------------------------ selftest

def _mutations(base):
    """(name, mutate(recording), expected (severity, substring) findings)."""
    muts = []
    trees = base["help.json"]["trees"]

    def rename_windows(r):
        for b in r["help.json"]["trees"].values():
            page = b.get("query")
            if page and "windows" in page["commands"]:
                page["commands"]["windowz"] = page["commands"].pop("windows")
                for path in [p for p in b if p == "query windows" or p.startswith("query windows ")]:
                    b["windowz" .join(path.rsplit("windows", 1))] = b.pop(path)
    muts.append(("rename `query windows`", rename_windows, [(REG, "`windows` renamed to `windowz`")]))

    def drop_option(r):
        for b in r["help.json"]["trees"].values():
            b.get("query layout", {}).get("options", {}).pop("--space-id", None)
    muts.append(("drop `query layout --space-id`", drop_option, [(REG, "option `--space-id` removed")]))

    def positional_to_flag(r):
        for b in r["help.json"]["trees"].values():
            page = b.get("execute window resize-by")
            if page:
                page["arguments"] = []
                page["options"]["--amount"] = {"short": None, "value": "<AMOUNT>", "required": True, "about": "",
                                               "default": None, "possible": None, "aliases": None}
    muts.append(("resize-by takes --amount", positional_to_flag,
                 [(REG, "positional arguments changed"), (REG, "new required option `--amount`")]))

    def argv_exit(r):
        e = r["argv.json"]["static"].get("query window: debug-text form")
        for b in ("rift", "rift-cli"):
            if e and b in e:
                e[b].update({"exit": 2, "stage": "parse", "stderr": {"first": "error: invalid value"}})
    muts.append(("debug-text window ids rejected", argv_exit, [(REG, "exit 1/sent -> 2/parse")]))

    def argv_accept(r):
        e = r["argv.json"]["static"].get("execute window focus: --window-server-id alone")
        for b in ("rift", "rift-cli"):
            if e and b in e:
                e[b].update({"exit": 1, "stage": "sent", "stderr": {"first": "Communication error: x"}})
    muts.append(("--window-server-id alone now accepted", argv_accept, [(REV, "exit 2/parse -> 1/sent")]))

    def parity_break(r):
        page = r["help.json"]["trees"]["rift-cli"].get("query windows")
        if page:
            page["usage"] += " [EXTRA]"
    muts.append(("rift-cli diverges", parity_break, [(REG, "rift and rift-cli differ in usage")]))

    shapes = base["queries.json"]["exercise"]
    probe = "query windows --space-id <S>" if "query windows --space-id <S>" in shapes else None
    if probe:
        def drop_field(r):
            sh = r["queries.json"]["exercise"][probe]["shape"]
            for p in [p for p in sh if p == "$[].is_tiled" or p.startswith("$[].is_tiled.")]:
                del sh[p]
        muts.append(("drop `is_tiled` from windows", drop_field, [(REG, "missing field `$[].is_tiled`")]))

        def retype(r):
            r["queries.json"]["exercise"][probe]["shape"]["$[].window_server_id"]["types"] = ["str"]
        muts.append(("window_server_id becomes a string", retype, [(REG, "type of `$[].window_server_id` changed")]))

        def add_field(r):
            r["queries.json"]["exercise"][probe]["shape"]["$[].revision"] = {"types": ["int"]}
        muts.append(("windows gain `revision`", add_field, [(REV, "new field `$[].revision`")]))

        def wrap(r):
            sh = r["queries.json"]["exercise"][probe]["shape"]
            new = {"$": {"types": ["object"]}, "$.revision": {"types": ["int"]}, "$.windows": {"types": ["array"]}}
            for p, e in sh.items():
                if p != "$":
                    new["$.windows" + p[1:]] = e
            r["queries.json"]["exercise"][probe]["shape"] = new
        muts.append(("windows wrapped in a snapshot object", wrap,
                     [(REG, "type of `$` changed: array -> object")]))
    lay = next((n for n in shapes if n.startswith("query layout --space-id <S> [traditional, stacked]")), None)
    if lay:
        kinds = (shapes[lay]["shape"].get("$.container_tree.layout_kind") or {}).get("values", [])
        stack_kind = next((v for v in kinds if v.endswith("_stack")), None)
        if stack_kind:
            def rename_value(r):
                e = r["queries.json"]["exercise"][lay]["shape"]["$.container_tree.layout_kind"]
                e["values"] = sorted((set(e["values"]) - {stack_kind}) | {"stack_" + stack_kind})
            muts.append(("layout_kind value renamed", rename_value,
                         [(REG, "no longer takes the value %r" % stack_kind),
                          (REV, "new value %r" % ("stack_" + stack_kind))]))
    steps = base["execute.json"].get("steps", {})
    if "execute window toggle-float [float]" in steps:
        def stdout_change(r):
            r["execute.json"]["steps"]["execute window toggle-float [float]"]["stdout"] = {"literal": "ok"}
        muts.append(("execute reply changes", stdout_change, [(REG, "stdout")]))

        def effect_gone(r):
            r["execute.json"]["steps"]["execute window toggle-float [float]"]["effect"] = {"observed": False}
        muts.append(("toggle-float stops working", effect_gone, [(REG, "had an observable effect, now none")]))

        def step_gone(r):
            del r["execute.json"]["steps"]["execute window toggle-float [float]"]
        muts.append(("variant disappears", step_gone, [(REG, "not exercised this time")]))
    if base["events.json"].get("kinds"):
        kind = "stacks_changed" if "stacks_changed" in base["events.json"]["kinds"] else base["events.json"]["kinds"][0]

        def drop_kind(r):
            r["events.json"]["kinds"].remove(kind)
            r["events.json"]["shapes"].pop(kind, None)
        muts.append(("event kind %s no longer emitted" % kind, drop_kind,
                     [(REG, "event kind no longer emitted")]))
    if base["protocol.json"].get("vocabulary", {}).get("LayoutCommand"):
        def vocab(r):
            v = r["protocol.json"]["vocabulary"]["LayoutCommand"]
            v.pop("toggle_stack", None)
            v["toggle_stacked"] = ""
        muts.append(("protocol variant renamed", vocab,
                     [(REG, "variant `toggle_stack` removed"), (REV, "new variant `toggle_stacked`")]))
    del trees
    return muts


def cmd_selftest(args):
    against = args.against or newest_baseline()
    base = load_recording(against)
    failures = []
    same = compare_all(base, copy.deepcopy(base))
    if same:
        failures.append("the baseline compared with itself gave %d finding(s): %s" % (len(same), same[:3]))
    say("identity: %s" % ("FAIL" if same else "no findings, as it should"))
    for name, mutate, expected in _mutations(base):
        cur = copy.deepcopy(base)
        mutate(cur)
        found = compare_all(base, cur)
        missing = [(sev, text) for sev, text in expected
                   if not any(f["sev"] == sev and text in f["msg"] for f in found)]
        verdict = "caught" if not missing else "MISSED %s" % missing
        say("  %-46s %s (%d finding(s))" % (name, verdict, len(found)))
        if missing:
            failures.append("%s: expected %s, got %s" % (name, missing, [f["msg"] for f in found][:5]))
    if not args.offline:
        # The same thing end to end: a live read-only collection compared
        # with a baseline copy someone has tampered with.
        say("live: a mutated copy of %s against the guest" % os.path.relpath(against, REPO))
        mutated = copy.deepcopy(base)
        page = mutated["help.json"]["trees"]["rift"].get("query", {})
        page.get("commands", {})["windowz"] = page.get("commands", {}).pop("windows", "")
        mutated["argv.json"]["static"]["query window: bad JSON"]["rift"]["exit"] = 0
        for section in ("static", "exercise"):
            for probe in mutated["queries.json"][section].values():
                if probe.get("form") == "query displays" and "$[].frame" in probe.get("shape", {}):
                    probe["shape"]["$[].frame"] = {"types": ["str"]}
        tmp = tempfile.mkdtemp(prefix="cli-contract-selftest-")
        write_recording(mutated, tmp)
        collected = host_collect_static()
        cur = normalised(build_recording(collected, None, host_protocol()))
        found = compare_all(load_recording(tmp), cur)
        for sev, text in ((REG, "subcommand `windowz` renamed to `windows`"), (REG, "exit 0/"),
                          (REG, "type of `$[].frame` changed")):
            ok = any(f["sev"] == sev and text in f["msg"] for f in found)
            say("  %-46s %s" % (text, "caught" if ok else "MISSED"))
            if not ok:
                failures.append("live: expected %r" % text)
    if failures:
        say("\nSELFTEST FAILED:")
        for f in failures:
            say("  " + f)
        return 1
    say("\nselftest: every planted change was reported")
    return 0


# ===================================================================== main

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", action="store_true", help="record baseline/<rift --version>/")
    mode.add_argument("--check", action="store_true", help="compare the guest's build with baseline/LATEST")
    mode.add_argument("--selftest", action="store_true", help="prove planted changes are reported")
    mode.add_argument("--collect", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--meta", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--exercise", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--static", action="store_true", help="read-only probes only: no VM lock, no exercise")
    ap.add_argument("--exercise-json", help="reuse a saved exercise result")
    ap.add_argument("--against", help="baseline directory to compare with (default: baseline/LATEST)")
    ap.add_argument("--allow-display-change", action="store_true",
                    help="compare although the guest's display set differs from the baseline's")
    ap.add_argument("--offline", action="store_true", help="selftest without the VM")
    ap.add_argument("--token", help=argparse.SUPPRESS)
    ap.add_argument("--only", help=argparse.SUPPRESS)
    ap.add_argument("--debug", action="store_true",
                    help="keep raw readings of every exercise step in the guest's /tmp/cli-contract/raw")
    args = ap.parse_args()
    if args.collect:
        return guest_collect()
    if args.meta:
        sys.stdout.write(json.dumps(guest_meta(), sort_keys=True))
        return 0
    if args.exercise:
        return guest_exercise(args.token, (args.only or "").split(",") if args.only else None, args.debug)
    if args.baseline:
        return cmd_baseline(args)
    if args.check:
        return cmd_check(args)
    return cmd_selftest(args)


if __name__ == "__main__":
    sys.exit(main())
