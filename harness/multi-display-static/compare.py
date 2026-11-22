"""Compare two recordings of multi-display-static, group by group.

Pure functions over the JSON the guest writes, so `--check`, `--compare` and
the offline selftest all judge with the same code, and the selftest proves the
judging can fail without needing the VM.

What counts as what:

- REGRESSION: a check that passed in the baseline fails now, or is no longer
  evaluated; a check that did not exist and fails now; a step that no longer
  runs; a group that stopped early when the baseline's did not.
- FIXED: a check that failed in the baseline passes now. Review it: a build
  that "fixes" a guarantee by no longer reaching it reads the same way.
- CHANGE: any other difference in what a step recorded -- a direction picking
  another display, a tree in another order, a frame more than 2 px away, a
  command's exit status. Not a verdict; every one needs a reason.
- STANDING: a check that fails in both. Listed once, so a known failure stays
  visible without failing every check run.
- RESTORE: the run could not put the guest back. Not about rift's behaviour,
  but it poisons whatever runs next, so it fails the check outright.
"""

REG, FIXED, CHANGE, STANDING, NEW, RESTORE = "REGRESSION", "FIXED", "CHANGE", "STANDING", "NEW", "RESTORE"
TOL = 2
MISSING = object()


def diff(a, b, path, out):
    """Every leaf where two results differ; numbers within TOL are equal,
    since the window server rounds and apps snap to whole points."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            diff(a.get(k, MISSING), b.get(k, MISSING), "%s.%s" % (path, k) if path else k, out)
        return
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, "%s[%d]" % (path, i), out)
        return
    if isinstance(a, bool) or isinstance(b, bool):
        if a is not b:
            out.append((path, a, b))
        return
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if abs(a - b) > TOL:
            out.append((path, a, b))
        return
    if a != b:
        out.append((path, a, b))


def show(value):
    if value is MISSING:
        return "(absent)"
    text = repr(value)
    return text if len(text) <= 160 else text[:157] + "..."


def comparable(base_meta, cur_meta):
    """None when two recordings measured the same display set, else why not.
    Geometry from another set -- other displays, sizes, scales, arrangement,
    or the Dock or menu bar somewhere else -- is not comparable at all: every
    slot moves, and the comparison would be about the guest, not the build."""
    b, c = base_meta.get("environment"), cur_meta.get("environment")
    if not b or not c:
        return "a recording has no record of its display set (%s)" % ("baseline" if not b else "current")
    out = []
    diff(b, c, "", out)
    if out:
        return "recorded under a different display set: " + "; ".join(
            "%s %s -> %s" % (path, show(x), show(y)) for path, x, y in out[:6])
    return None


def compare_group(group, base, cur):
    """Findings for one group: a list of (kind, where, what)."""
    out = []
    for p in cur.get("problems") or []:
        out.append((RESTORE, group, p))
    if cur.get("aborted") and not base.get("aborted"):
        out.append((REG, group, "the group stopped early: %s" % cur["aborted"]))
    bsteps = {s["id"]: s for s in base.get("steps") or []}
    csteps = {s["id"]: s for s in cur.get("steps") or []}
    missing = [sid for sid in bsteps if sid not in csteps]
    if missing:
        out.append((REG, group, "%d step(s) no longer run: %s" % (
            len(missing), ", ".join(missing[:12]) + (" ..." if len(missing) > 12 else ""))))
    for sid, bs in bsteps.items():
        cs = csteps.get(sid)
        if cs is None:
            continue
        here = "%s/%s" % (group, sid)
        bchecks = {c["name"]: c for c in bs.get("checks") or []}
        cchecks = {c["name"]: c for c in cs.get("checks") or []}
        for name, bc in bchecks.items():
            cc = cchecks.get(name)
            if cc is None:
                if bc["ok"]:
                    out.append((REG, here, "%s: passed in the baseline, no longer evaluated" % name))
                continue
            if bc["ok"] and not cc["ok"]:
                out.append((REG, here, "%s: passed in the baseline, fails now: %s" % (name, cc.get("detail"))))
            elif not bc["ok"] and cc["ok"]:
                out.append((FIXED, here, "%s: failed in the baseline (%s), passes now" % (name, bc.get("detail"))))
            elif not bc["ok"] and not cc["ok"]:
                out.append((STANDING, here, "%s: %s" % (name, cc.get("detail"))))
        for name, cc in cchecks.items():
            if name in bchecks:
                continue
            if not cc["ok"]:
                out.append((REG, here, "%s: a new check, and it fails: %s" % (name, cc.get("detail"))))
            else:
                out.append((NEW, here, "%s: a new check, passing" % name))
        for field in ("cmd", "exit", "error"):
            if bs.get(field) != cs.get(field):
                out.append((CHANGE, here, "%s %s -> %s" % (field, show(bs.get(field)), show(cs.get(field)))))
        changes = []
        diff(bs.get("result") or {}, cs.get("result") or {}, "", changes)
        for path, a, b in changes:
            out.append((CHANGE, here, "%s: %s -> %s" % (path, show(a), show(b))))
    for sid in csteps:
        if sid not in bsteps:
            out.append((NEW, "%s/%s" % (group, sid), "a step the baseline does not have"))
    return out


def compare(base_groups, cur_groups, allow_display_change=False):
    """Findings across every group the current recording has. Returns
    (findings, refusal): a refusal means nothing was compared."""
    findings = []
    for group, cur in sorted(cur_groups.items()):
        base = base_groups.get(group)
        if base is None:
            findings.append((NEW, group, "no baseline for this group"))
            continue
        why = comparable(base.get("meta") or {}, cur.get("meta") or {})
        if why and not allow_display_change:
            return [], "%s: %s" % (group, why)
        findings.extend(compare_group(group, base, cur))
    return findings, None


ORDER = (RESTORE, REG, FIXED, CHANGE, NEW, STANDING)


def render(findings):
    lines = []
    for kind in ORDER:
        mine = [f for f in findings if f[0] == kind]
        if not mine:
            continue
        lines.append("")
        lines.append("%s (%d)" % (kind, len(mine)))
        for _, where, what in mine:
            lines.append("  %-40s %s" % (where, what))
    return "\n".join(lines)


def verdict(findings):
    kinds = {f[0] for f in findings}
    if RESTORE in kinds:
        return 3
    if REG in kinds:
        return 1
    return 0
