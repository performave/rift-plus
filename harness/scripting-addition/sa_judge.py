"""Verdicts and comparisons for the scripting-addition harness, as pure functions.

Nothing here touches the guest. `judge` turns one run's recorded readings into
verdicts, and `compare` turns a baseline and a new run into findings, so that
the selftest can feed both of them a recording with a fault planted in it and
show that the fault is reported -- the same code path a real run takes, minus
the guest. Every verdict that guards an invariant fails the run; nothing a run
is supposed to guard is only printed.

Runs on the host (Python 3.9+) and in the guest (Python 3.9).
"""
import copy
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))


def load_expect(path=None):
    path = path or os.path.join(HERE, "fixtures", "expect.json")
    with open(path) as fh:
        return json.load(fh)


def plant_wrong_expectation(expect):
    """The live selftest's planted fault: make the desktop picture manager
    required. macOS 27.2 rewrote it in Swift and the payload cannot find it,
    so a run told to need it has to fail on exactly that."""
    for a in expect["attributes"]:
        if a["name"] == "desktop picture manager":
            a["required"] = True
    return expect


def flag_table(expect):
    return [(a["bit"], a["name"], a["required"]) for a in expect["attributes"]]


def decode_flags(attributes, expect):
    return {name: bool(attributes & bit) for bit, name, _ in flag_table(expect)}


def missing_required(attributes, expect):
    return [name for bit, name, required in flag_table(expect) if required and not attributes & bit]


def diagnose_missing(missing, expect):
    """What a set of missing required flags means, per the version-gate memory:
    all of them at once is the payload's macOS gate or search hints sitting
    past their match; one or two is real pattern drift in Dock."""
    required = [name for _, name, req in flag_table(expect) if req]
    if not missing:
        return "none missing"
    if set(missing) == set(required):
        return ("every required flag missing at once: the payload's macOS version gate "
                "(verify_os_version) or hints past their match, not pattern drift")
    return "pattern drift in this Dock: %s" % ", ".join(missing)


def stats(values):
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None

    def pct(p):
        k = (len(vals) - 1) * p
        lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
        return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 2)
    return {"n": len(vals), "min": round(vals[0], 2), "p50": pct(0.5), "p90": pct(0.9),
            "max": round(vals[-1], 2)}


# ------------------------------------------------------------------- judging

class Verdicts:
    def __init__(self):
        self.items = []

    def add(self, vid, check, ok, detail="", guard=True):
        self.items.append({"id": vid, "check": check, "ok": bool(ok), "guard": guard,
                           "detail": detail})

    def unmeasured(self, vid, check, why):
        self.items.append({"id": vid, "check": check, "ok": None, "guard": False,
                           "detail": "not measured: %s" % why})


def _get(d, *path):
    for key in path:
        if not isinstance(d, dict) or key not in d:
            return None
        d = d[key]
    return d


def judge(result, expect):
    """Every verdict one run's readings support. `ok` None means the
    precondition for measuring it did not hold; that is reported, not passed."""
    v = Verdicts()
    bounds = expect["bounds"]
    _judge_static(result.get("static"), v)
    _judge_status(result.get("status"), expect, v)
    _judge_dock_log(result.get("dock_log"), v, "SA-11/SA-12", "the running payload")
    _judge_sudoers(result.get("sudoers"), v)
    _judge_switch(result.get("switch"), bounds, v)
    _judge_special(result.get("special"), v)
    _judge_methods(result.get("methods"), v)
    _judge_forgotten(result.get("forgotten"), bounds, v)
    _judge_desktop_move(result.get("desktop_move"), v)
    _judge_dock_visibility(result.get("dock_visibility"), v)
    _judge_recovery(result.get("recovery"), result.get("status"), result.get("preflight"),
                    expect, bounds, v)
    _judge_space_crash(result.get("space_crash"), expect, bounds, v)
    restore = result.get("restore")
    if restore is not None:
        v.add("harness", "the run put back everything it moved", restore.get("ok"),
              "; ".join(s for s in restore.get("problems", [])) or "clean")
    return mark_known(v.items, expect)


def _judge_static(static, v):
    if not static:
        return
    a, b = static.get("osax_version_common_h"), static.get("osax_version_osax_rs")
    v.add("SA-02", "OSAX_VERSION agrees in src/osax/common.h and src/sys/osax.rs",
          a is not None and a == b, "common.h %s, osax.rs %s" % (a, b))
    gate = static.get("payload_gate_arm64") or []
    major = static.get("guest_macos_major")
    if major is not None:
        v.add("SA-11", "the payload's macOS gate admits the guest's major version",
              major in gate, "guest %s, gate admits %s" % (major, gate))


def _judge_status(status, expect, v):
    if not status:
        v.unmeasured("SA-01", "the addition is loaded and healthy", "no status recorded")
        return
    v.add("SA-01", "`rift sa status` says loaded and healthy, exit 0",
          status.get("healthy") and status.get("exit") == 0,
          "%s (exit %s)" % (status.get("line1"), status.get("exit")))
    attrs = status.get("attributes")
    if attrs is not None:
        missing = missing_required(attrs, expect)
        v.add("SA-13", "every required attribute present (dock.spaces, add, remove, move space)",
              not missing, "attributes %s; %s" % (hex(attrs), diagnose_missing(missing, expect)))
    hs = status.get("handshake")
    v.add("SA-01", "the payload answers a handshake on %s" % status.get("socket", "its socket"),
          bool(hs) and hs.get("ms", 1e9) <= expect["bounds"]["handshake_ms"],
          json.dumps(hs) if hs else "no answer")
    if hs and status.get("version"):
        v.add("SA-02", "the handshake and `sa status` agree on the payload version",
              hs.get("version") == status.get("version"),
              "handshake %s, status %s" % (hs.get("version"), status.get("version")))
    bundle = status.get("bundle") or {}
    v.add("SA-01", "the bundle is installed and is the payload's version",
          bundle.get("installed") and bundle.get("plist_version") == status.get("version"),
          json.dumps(bundle))
    caps = status.get("caps") or {}
    if caps.get("dock") and caps.get("loader"):
        v.add("SA-01", "the loader's arm64e capability byte matches the running Dock's",
              caps.get("match"), json.dumps(caps))
    signing = status.get("signing") or {}
    for part in ("loader", "payload"):
        s = signing.get(part)
        if s:
            v.add("SA-03", "the injected %s is ad-hoc signed without the hardened runtime" % part,
                  s.get("adhoc") and not s.get("runtime"), s.get("flags", ""))


def _judge_dock_log(log, v, vid, what):
    if not log:
        return
    if not log.get("lines"):
        v.unmeasured(vid, "the payload's own load report in Dock's log (%s)" % what,
                     log.get("why") or "no [rift-sa] lines found")
        return
    v.add(vid, "the payload's macOS gate passed (%s)" % what, log.get("gate") == "passed",
          "gate %s for macOS %s" % (log.get("gate"), log.get("macos")))
    symbols = log.get("symbols") or {}
    needed = ["dock.spaces", "addSpace", "removeSpace"]
    lost = [s for s in needed if _get(symbols, s, "state") != "found"]
    moves = _get(symbols, "moveSpace", "state") == "found" or log.get("move_route") == "skylight"
    v.add(vid, "Dock's code for every required command was found (%s)" % what,
          not lost and moves,
          "missing %s; move route %s" % (lost or "none", log.get("move_route")))
    v.add(vid, "the payload is listening (%s)" % what, log.get("listening"), "")


def _judge_sudoers(s, v):
    if not s:
        return
    if s.get("error"):
        v.unmeasured("SA-10", "the sudoers pin report", s["error"])
        return
    v.add("SA-10", "the deployed binary's pin is current at the start (environment)",
          s.get("real") == "current", "state %s" % s.get("real"), guard=False)
    v.add("SA-10", "a byte-identical copy at another path reads the rule as current (the digest decides)",
          s.get("copy_identical") == "current", "state %s" % s.get("copy_identical"))
    v.add("SA-10", "a rebuilt (re-signed) binary reads the rule as stale, naming the pinned path",
          s.get("copy_resigned") == "stale" and s.get("stale_names") == s.get("real_path"),
          "state %s, names %s" % (s.get("copy_resigned"), s.get("stale_names")))
    codes = s.get("status_exits") or {}
    v.add("SA-10", "the rule state never changes `sa status`'s exit code while the payload is healthy",
          codes and all(c == 0 for c in codes.values()), json.dumps(codes))
    rt = s.get("roundtrip")
    if rt is None:
        return
    if rt.get("error"):
        v.add("SA-10", "the install-sudoers round trip ran", False, rt["error"])
        return
    v.add("SA-10", "install-sudoers from another build re-pins the rule to that build",
          _get(rt, "pinned_to_copy", "real") == "stale" and _get(rt, "pinned_to_copy", "copy") == "current",
          json.dumps(rt.get("pinned_to_copy")))
    v.add("SA-10", "uninstall-sudoers removes the rule (status says missing)",
          _get(rt, "uninstalled", "real") == "missing", json.dumps(rt.get("uninstalled")))
    v.add("SA-10", "install-sudoers from the deployed binary pins it again (current)",
          _get(rt, "reinstalled", "real") == "current", json.dumps(rt.get("reinstalled")))
    v.add("SA-10", "the rule file is byte for byte what it was", rt.get("rule_restored"),
          rt.get("rule_detail", ""))


def _judge_switch_block(block, label, bounds, v, flight_needed=True):
    if not block:
        return
    rift = block.get("rift")
    if rift:
        v.add("SA-05", "%s: every `space switch-to` landed on its target" % label,
              rift["n"] > 0 and rift["landed"] == rift["n"],
              "%d of %d landed within %d ms" % (rift["landed"], rift["n"], bounds["switch_landed_ms"]))
        v.add("SA-05", "%s: no `space switch-to` overshot its target" % label,
              rift["overshoot"] == 0, "%d overshot" % rift["overshoot"])
        asked = rift.get("sa_asked")
        if flight_needed and asked is not None:
            v.add("SA-05", "%s: rift asked the addition once per switch and was told yes" % label,
                  asked == rift["n"] and rift.get("sa_true") == rift["n"],
                  "%s asked, %s true, of %d" % (asked, rift.get("sa_true"), rift["n"]))
        elif flight_needed:
            v.unmeasured("SA-05", "%s: rift asked the addition once per switch" % label,
                         "no flight-recorder reading")
    for key, how in (("rift_view", "`switch-to`"), ("rift_view_after_socket", "SPACE_FOCUS sent past rift")):
        view = block.get(key)
        if view:
            v.add("SP-13", "%s: after %s, rift's `query displays` names the desktop the window server shows" % (
                label, how), view.get("agrees"), json.dumps(view))
    sock = block.get("socket")
    if sock:
        v.add("SA-05", "%s: SPACE_FOCUS to a known desktop answered 1 every time" % label,
              sock["n"] > 0 and sock["verdict_1"] == sock["n"],
              "%d of %d answered 1, %d answered 0, %d no reply" % (
                  sock["verdict_1"], sock["n"], sock["verdict_0"], sock["no_reply"]))
        v.add("SA-05", "%s: every switch the payload issued landed (the verdict is never a false yes)" % label,
              sock["landed"] == sock["verdict_1"],
              "%d of %d issued switches landed" % (sock["landed"], sock["verdict_1"]))
        v.add("SA-05", "%s: no direct switch overshot" % label, sock["overshoot"] == 0,
              "%d overshot" % sock["overshoot"])


def _judge_switch(sw, bounds, v):
    if not sw:
        return
    if sw.get("error"):
        v.unmeasured("SA-05", "space switching through the addition", sw["error"])
        return
    _judge_switch_block(sw.get("unloaded"), "unloaded", bounds, v)
    _judge_switch_block(sw.get("loaded"), "under load", bounds, v)


def _judge_special(sp, v):
    if not sp:
        return
    shown = sp.get("already_showing")
    if shown:
        v.add("SP-13", "`switch-to` the desktop already shown asks the addition nothing and switches nothing",
              shown.get("sa_asked") == 0 and shown.get("layout_same"),
              "asked %s, layout same %s" % (shown.get("sa_asked"), shown.get("layout_same")))
    oor = sp.get("out_of_range")
    if oor:
        v.add("SP-13", "`switch-to` past the last desktop asks the addition nothing and leaves Dock up",
              oor.get("sa_asked") == 0 and oor.get("dock_alive") and oor.get("layout_same"),
              json.dumps({k: oor.get(k) for k in ("sa_asked", "dock_alive", "layout_same", "exit")}))


def _judge_methods(m, v):
    if not m:
        return
    if m.get("error"):
        v.unmeasured("SA-05", "space_switch_method modes", m["error"])
        return
    for method in ("auto", "scripting_addition"):
        r = m.get(method)
        if not r:
            continue
        v.add("SA-05", "space_switch_method = %s: every switch went through the addition and landed" % method,
              r.get("set") and r["n"] > 0 and r.get("sa_asked") == r["n"] and r.get("sa_true") == r["n"]
              and r.get("landed") == r["n"] and r.get("overshoot") == 0,
              json.dumps({k: r.get(k) for k in ("set", "n", "sa_asked", "sa_true", "landed", "overshoot")}))
    g = m.get("gesture")
    if g:
        v.add("SP-12", "space_switch_method = gesture: the addition is never asked",
              g.get("set") and g.get("sa_asked") == 0,
              json.dumps({k: g.get(k) for k in ("set", "n", "sa_asked", "landed", "overshoot")}))
    v.add("IC", "space_switch_method put back as it was", m.get("restored"),
          "%s -> %s" % (m.get("original"), m.get("final")))


def _judge_forgotten(f, bounds, v):
    if not f:
        return
    if not f.get("forgotten_id"):
        v.unmeasured("SA-04", "a forgotten desktop id cannot hurt Dock",
                     f.get("why") or "could not make and forget a desktop")
        return
    for probe in f.get("probes", []):
        expect_zero = probe["op"].startswith("focus")
        ok = probe.get("dock_alive") and probe.get("layout_same") and probe.get("handshake_ms") is not None \
            and probe["handshake_ms"] <= bounds["forgotten_probe_handshake_ms"]
        if expect_zero:
            ok = ok and probe.get("reply") == 0
        v.add("SA-04", "%s on a forgotten desktop: Dock stays up and nothing moves%s" % (
            probe["op"], ", verdict 0" if expect_zero else ""), ok, json.dumps(probe))
    oor = f.get("rift_switch")
    if oor:
        v.add("SA-04", "`space switch-to` the index the forgotten desktop had leaves Dock up and the layout alone",
              oor.get("dock_alive") and oor.get("layout_same"), json.dumps(oor))


def _judge_desktop_move(dm, v):
    if not dm:
        return
    if dm.get("error") and not dm.get("checks"):
        v.unmeasured("SA-12", "desktop moves through the addition", dm["error"])
        return
    for c in dm.get("checks", []):
        v.add("SA-12", c["name"], c["ok"], c.get("detail", ""))
    for why in dm.get("skipped") or []:
        name, _, reason = why.partition(": ")
        v.unmeasured("SA-12", name, reason)
    if dm.get("dock_walk") == "unavailable":
        v.unmeasured("SA-12", "Dock's own ⌃→ order agrees with the window server's",
                     dm.get("dock_walk_why") or "⌃→ did not walk the desktops before anything moved")
    seam = dm.get("seam")
    if seam:
        if seam.get("error"):
            v.unmeasured("SA-12", "windows on a desktop moved to the other display stay on it", seam["error"])
        else:
            v.add("SA-12", "every window on a desktop moved to the other display is on that display",
                  seam.get("ok"), json.dumps(seam.get("windows")))


def _judge_dock_visibility(dv, v):
    if not dv:
        return
    if not dv.get("steps"):
        v.unmeasured("SA-06", "Dock visibility after a teleport", dv.get("error") or "no steps ran")
        return
    if not dv.get("detector_ok"):
        v.unmeasured("SA-06", "Dock visibility after a teleport",
                     "the screenshot detector could not see the Dock on a desktop (%s rows)" % dv.get("calibration_rows"))
        return
    if dv.get("control_hidden") is False:
        # Dock's own transition into fullscreen left it up: either the reading
        # or the premise is off, and neither is the payload's doing.
        v.unmeasured("SA-06", "Dock visibility after a teleport",
                     "the Dock did not hide on macOS's own transition into fullscreen either")
        return
    for step in dv["steps"]:
        if step.get("expect") is None:
            continue
        ok = step.get("seen") == step["expect"]
        if step.get("teleport"):
            ok = ok and step.get("landed") and step.get("sa_true") in (True, None)
        v.add("SA-06", "%s: the Dock is %s" % (step["step"], step["expect"]), ok, json.dumps(step))


def _judge_recovery(r, status, preflight, expect, bounds, v):
    if not r:
        return
    if r.get("error") and r.get("healthy_s") is None:
        v.add("SA-08", "the addition came back after `killall Dock`", False, r["error"])
        return
    v.add("SA-08", "after `killall Dock`, `sa status` is healthy again within %ds" % bounds["recovery_healthy_s"],
          r.get("healthy_s") is not None and r["healthy_s"] <= bounds["recovery_healthy_s"],
          "dock back %ss, socket %ss, healthy %ss" % (r.get("dock_back_s"), r.get("socket_back_s"), r.get("healthy_s")))
    v.add("SA-08", "Dock really restarted (a new pid)", r.get("dock_pid_after") not in (None, r.get("dock_pid_before")),
          "%s -> %s" % (r.get("dock_pid_before"), r.get("dock_pid_after")))
    log = r.get("supervisor") or {}
    v.add("SA-08", "rift's supervisor noticed, reloaded through run_on_start, and re-applied its settings",
          log.get("stopped") and log.get("asked_back") and log.get("reapplied"),
          json.dumps({k: log.get(k) for k in ("stopped", "asked_back", "reapplied", "failed")}))
    if r.get("attributes_after") is not None and r.get("attributes_before") is not None:
        v.add("SA-13", "the reloaded payload reports the flags the first one did",
              r["attributes_after"] == r["attributes_before"],
              "%s -> %s" % (hex(r["attributes_before"]), hex(r["attributes_after"])))
    if r.get("attributes_after") is not None:
        v.add("SA-07", "the first payload in the new Dock found and patched ANIM_TIME",
              bool(r["attributes_after"] & 0x40), hex(r["attributes_after"]))
    _judge_dock_log(r.get("dock_log"), v, "SA-11/SA-12", "the reloaded payload")
    anim = _get(preflight, "config", "space_switch_animation") or {}
    if anim.get("enabled") and r.get("attributes_after") is not None and r["attributes_after"] & 0x80:
        v.add("SA-07", "space_switch_animation was replayed into the new payload (the step is hooked)",
              _get(r, "dock_log", "hooked") is True, "hooked %s" % _get(r, "dock_log", "hooked"))
    post = r.get("post_switch")
    if post:
        v.add("SA-05", "the first switch after the reload goes through the addition (no cooldown)",
              post.get("sa_asked") == post.get("n") and post.get("sa_true") == post.get("n")
              and post.get("landed") == post.get("n") and post.get("n", 0) > 0,
              json.dumps(post))
    load = r.get("sa_load")
    if load:
        v.add("SA-09", "`sudo rift sa load` on a live payload reports healthy and that rift re-applied its settings",
              load.get("exit") == 0 and "healthy" in (load.get("out") or "")
              and "re-applied its settings" in (load.get("out") or ""),
              (load.get("out") or load.get("err") or "").strip())


SPACE_CRASH_CHECK = ("Dock survives the space_target = focus create/destroy sequence and the next "
                     "create or destroy on the other display")


def _judge_space_crash(sc, expect, bounds, v):
    if not sc:
        return
    if sc.get("error"):
        v.unmeasured("SA-04", SPACE_CRASH_CHECK, sc["error"])
        return
    ran = [st for st in sc.get("steps", []) if not st.get("skipped")]
    if not ran:
        v.unmeasured("SA-04", SPACE_CRASH_CHECK, "every step was skipped")
        return
    crashes = [st for st in ran if st.get("crashed")]
    detail = "%d steps, crashed at %s" % (len(ran), [st["step"] for st in crashes] or "none")
    if crashes and crashes[0].get("reports"):
        detail += "; %s" % "; ".join(crashes[0]["reports"][0].get("frames", [])[:2])
    v.add("SA-04", SPACE_CRASH_CHECK, not crashes, detail)
    if crashes:
        st = crashes[0]
        rec, sup = st.get("recovery") or {}, st.get("supervisor") or {}
        v.add("SA-08", "after Dock crashed in the space sequence, the supervisor reloaded the addition through "
              "run_on_start and `sa status` was healthy within %ds" % bounds["recovery_healthy_s"],
              rec.get("healthy_s") is not None and rec["healthy_s"] <= bounds["recovery_healthy_s"]
              and sup.get("asked_back") and sup.get("reapplied"),
              json.dumps({"recovery": rec, "supervisor": {k: sup.get(k) for k in ("stopped", "asked_back", "reapplied")}}))
    v.add("SA-04", "the space sequence left no desktop of the harness's behind", not sc.get("left_behind"),
          json.dumps(sc.get("left_behind")))


def mark_known(verdicts, expect):
    """Failures the current build is known to have (fixtures/expect.json,
    `known_failures`): still failures, still compared, but they do not fail a
    run on their own -- a baseline that records one is its reproduction."""
    known = expect.get("known_failures") or []
    for v in verdicts:
        v["known"] = v["ok"] is False and any(k in v["check"] for k in known)
    return verdicts


def failed(verdicts):
    return [x for x in verdicts if x["guard"] and x["ok"] is False and not x.get("known")]


def unmeasured(verdicts):
    return [x for x in verdicts if x["ok"] is None]


# ----------------------------------------------------------------- comparing

_ID_RE = re.compile(r"\b\d{2,}\b")


def norm(text):
    """Text with the parts that renumber as a matter of course taken out:
    desktop ids, pids, window ids. Short numbers (versions) stay."""
    return _ID_RE.sub("N", text or "").strip()


def _verdict_key(x):
    return "%s | %s" % (x["id"], x["check"])


def compare(base, now, expect):
    """Findings, each {"severity": regression|review|info, "where", "what"}.
    A finding says what changed and whether the harness considers it a
    regression; it is never a raw diff."""
    out = []

    def add(severity, where, what):
        out.append({"severity": severity, "where": where, "what": what})

    if base.get("display_signature") != now.get("display_signature"):
        add("incomparable", "displays", "recorded on %r, now %r: refusing to compare geometry or timing" % (
            base.get("display_signature"), now.get("display_signature")))
        return out
    if base.get("macos") != now.get("macos"):
        add("review", "macOS", "baseline on %s, now %s: Dock's code may have moved" % (
            base.get("macos"), now.get("macos")))
    # Other harnesses move the Dock between edges, hide it and change the
    # visible frames between runs. The verdicts stand on their own; readings
    # taken off the Dock's geometry are compared only when it is the same.
    bd, nd = _get(base, "context", "dock") or {}, _get(now, "context", "dock") or {}
    dock_same = not bd or not nd or (bd.get("prefs") == nd.get("prefs")
                                    and bd.get("display_bounds") == nd.get("display_bounds"))
    if not dock_same:
        add("review", "context", "the Dock is not where it was: %s on %s, baseline %s on %s; "
            "Dock readings are not compared" % (nd.get("prefs"), nd.get("display_bounds"),
                                               bd.get("prefs"), bd.get("display_bounds")))
    bf, nf = _get(base, "context", "visible_frames"), _get(now, "context", "visible_frames")
    if bf and nf and sorted(json.dumps(v, sort_keys=True) for v in bf.values()) != \
            sorted(json.dumps(v, sort_keys=True) for v in nf.values()):
        add("info", "context", "visible frames differ from the baseline's: %s, was %s" % (
            json.dumps(nf, sort_keys=True), json.dumps(bf, sort_keys=True)))

    bv = {_verdict_key(x): x for x in (base.get("verdicts") or [])}
    nv = {_verdict_key(x): x for x in (now.get("verdicts") or [])}
    for key, x in nv.items():
        b = bv.get(key)
        if x["ok"] is False and x["guard"]:
            if x.get("known") and (b is None or b["ok"] is not True):
                add("review", x["id"], "%s -- a known failure, still failing: %s" % (x["check"], x["detail"]))
            elif b is None or b["ok"] is not False:
                add("regression", x["id"], "%s -- now fails: %s" % (x["check"], x["detail"]))
            else:
                add("review", x["id"], "%s -- failed in the baseline too: %s" % (x["check"], x["detail"]))
        elif x["ok"] is None and b is not None and b["ok"] is not None:
            add("review", x["id"], "%s -- measured in the baseline, not now: %s" % (x["check"], x["detail"]))
        elif x["ok"] is True and b is not None and b["ok"] is False:
            add("review", x["id"], "%s -- failed in the baseline, passes now" % x["check"])
    for key, b in bv.items():
        if key not in nv and b["ok"] is not None:
            add("review", b["id"], "%s -- in the baseline, not checked now" % b["check"])

    _compare_status(base.get("status"), now.get("status"), expect, add)
    _compare_symbols(_get(base, "dock_log", "symbols"), _get(now, "dock_log", "symbols"), "running payload", add)
    _compare_symbols(_get(base, "recovery", "dock_log", "symbols"), _get(now, "recovery", "dock_log", "symbols"),
                     "reloaded payload", add)
    _compare_sudoers(base.get("sudoers"), now.get("sudoers"), add)
    _compare_switch(base.get("switch"), now.get("switch"), expect, add)
    _compare_methods(base.get("methods"), now.get("methods"), add)
    _compare_special(base.get("special"), now.get("special"), add)
    _compare_recovery(base.get("recovery"), now.get("recovery"), add)
    if dock_same:
        _compare_visibility(base.get("dock_visibility"), now.get("dock_visibility"), add)
    return out


def _compare_status(b, n, expect, add):
    if not b or not n:
        return
    if b.get("version") != n.get("version"):
        add("review", "SA-02", "payload version %s -> %s (an OSAX_VERSION bump: `sa load` restarts Dock for it)" % (
            b.get("version"), n.get("version")))
    ba, na = b.get("attributes"), n.get("attributes")
    if ba is not None and na is not None and ba != na:
        for bit, name, required in flag_table(expect):
            if bool(ba & bit) != bool(na & bit):
                gone = bool(ba & bit)
                severity = "regression" if (gone and required) else "review"
                add(severity, "SA-13", "attribute %s (%s) %s: %s -> %s" % (
                    hex(bit), name, "lost" if gone else "gained", hex(ba), hex(na)))
    for line in ("line1", "line2"):
        if norm(b.get(line)) != norm(n.get(line)):
            add("review", "SA-01/SA-10", "`sa status` %s reads differently:\n      was: %s\n      now: %s" % (
                line, b.get(line), n.get(line)))
    if b.get("rule_state") != n.get("rule_state"):
        add("review", "SA-10", "sudoers rule state %s -> %s" % (b.get("rule_state"), n.get("rule_state")))
    ba, na = b.get("animation") or {}, n.get("animation") or {}
    for key in ("anim_time_patched", "space_step_found", "space_step_hooked"):
        if key in ba and ba.get(key) != na.get(key):
            add("review", "SA-07", "animation patch: %s %s -> %s" % (key, ba.get(key), na.get(key)))


def _compare_symbols(b, n, what, add):
    if not b or not n:
        return
    for name in sorted(set(b) | set(n)):
        bs, ns = b.get(name) or {}, n.get(name) or {}
        if bs.get("state") != ns.get("state"):
            severity = "regression" if bs.get("state") == "found" else "review"
            add(severity, "SA-12", "%s, %s: %s -> %s" % (what, name, bs.get("state"), ns.get("state")))
        elif bs.get("via") != ns.get("via"):
            add("review", "SA-12", "%s, %s found by %s, was by %s" % (what, name, ns.get("via"), bs.get("via")))
        elif bs.get("offset") != ns.get("offset"):
            add("info", "SA-12", "%s, %s at %s, was %s" % (what, name, ns.get("offset"), bs.get("offset")))


def _compare_sudoers(b, n, add):
    if not b or not n:
        return
    for key in ("real", "copy_identical", "copy_resigned"):
        if b.get(key) != n.get(key):
            add("review", "SA-10", "sudoers %s reads %s, was %s" % (key, n.get(key), b.get(key)))
    for key in ("missing", "stale", "current"):
        bt, nt = _get(b, "texts", key), _get(n, "texts", key)
        if bt and nt and norm(bt) != norm(nt):
            add("review", "SA-10", "the %s-rule line reads differently:\n      was: %s\n      now: %s" % (key, bt, nt))


def _band(add, where, what, b, n, unit="ms", floor=25.0):
    if not b or not n:
        return
    for key in ("p50", "p90"):
        bv, nv = b.get(key), n.get(key)
        if bv is None or nv is None:
            continue
        if nv > max(2.0 * bv, bv + floor):
            add("review", where, "%s %s rose %.1f -> %.1f %s" % (what, key, bv, nv, unit))
        elif nv < bv / 2.0 - floor / 2.0:
            add("info", where, "%s %s fell %.1f -> %.1f %s" % (what, key, bv, nv, unit))


def _compare_switch(b, n, expect, add):
    if not b or not n:
        return
    for load in ("unloaded", "loaded"):
        bb, nb = b.get(load) or {}, n.get(load) or {}
        _band(add, "SA-05", "%s `switch-to` command-to-landed" % load,
              _get(bb, "rift", "latency_ms"), _get(nb, "rift", "latency_ms"))
        _band(add, "SA-05", "%s SPACE_FOCUS verdict" % load,
              _get(bb, "socket", "verdict_ms"), _get(nb, "socket", "verdict_ms"))
        _band(add, "SA-05", "%s verdict-to-landed readback" % load,
              _get(bb, "socket", "readback_ms"), _get(nb, "socket", "readback_ms"))
        brate, nrate = _get(bb, "socket", "readback_within_deadline_rate"), _get(nb, "socket", "readback_within_deadline_rate")
        if brate is not None and nrate is not None and nrate < brate - 0.25:
            add("review", "SA-05", "%s readback within %d ms fell %.0f%% -> %.0f%%" % (
                load, expect["readback_deadline_ms"], 100 * brate, 100 * nrate))


def _compare_methods(b, n, add):
    if not b or not n:
        return
    for method in ("auto", "scripting_addition", "gesture"):
        bm, nm = b.get(method) or {}, n.get(method) or {}
        for key in ("sa_asked", "landed"):
            if bm.get(key) != nm.get(key) and bm.get("n") == nm.get("n"):
                add("review", "SA-05/SP-12", "%s: %s %s -> %s of %s" % (method, key, bm.get(key), nm.get(key), nm.get("n")))


def _compare_special(b, n, add):
    if not b or not n:
        return
    for case in ("already_showing", "out_of_range"):
        bc, nc = b.get(case) or {}, n.get(case) or {}
        for key in ("exit", "out", "err"):
            if norm(str(bc.get(key))) != norm(str(nc.get(key))):
                add("review", "SP-13", "`switch-to` %s: %s %r -> %r" % (case.replace("_", " "), key, bc.get(key), nc.get(key)))


def _compare_recovery(b, n, add):
    if not b or not n:
        return
    bs, ns = b.get("healthy_s"), n.get("healthy_s")
    if bs is not None and ns is not None and ns > max(2 * bs, bs + 5):
        add("review", "SA-08", "recovery after killall Dock took %.1fs, was %.1fs" % (ns, bs))
    bo, no = b.get("outage_switch") or {}, n.get("outage_switch") or {}
    for key in ("sa_asked", "sa_true", "landed"):
        if bo.get(key) != no.get(key):
            add("review", "SA-05", "a switch during the Dock restart: %s %s -> %s" % (key, bo.get(key), no.get(key)))
    bl, nl = _get(b, "sa_load", "out"), _get(n, "sa_load", "out")
    if bl and nl and norm(bl) != norm(nl):
        add("review", "SA-09", "`sa load` on a live payload says something else:\n      was: %s\n      now: %s" % (
            bl.strip(), nl.strip()))


def _compare_visibility(b, n, add):
    if not b or not n:
        return
    bsteps = {s["step"]: s for s in b.get("steps", [])}
    for s in n.get("steps", []):
        old = bsteps.get(s["step"])
        if old and old.get("seen") != s.get("seen") and s.get("expect") is None:
            add("review", "SA-06", "%s: the Dock was %s, now %s" % (s["step"], old.get("seen"), s.get("seen")))


# ----------------------------------------------------------------- selftest

def faults(base):
    """Copies of a recording, each with one fault planted, and the finding or
    verdict each must produce. If the harness cannot see these it cannot see
    the real thing either."""
    out = []

    def fault(name, mutate, expect_text):
        rec = copy.deepcopy(base)
        if mutate(rec) is False:
            return
        out.append((name, rec, expect_text))

    def drop_flag(rec, bit):
        st = rec.get("status")
        if not st or st.get("attributes") is None:
            return False
        st["attributes"] &= ~bit
        return None

    fault("a required flag lost (add space)", lambda r: drop_flag(r, 0x04), "add space")
    fault("every required flag lost (the version gate)",
          lambda r: drop_flag(r, 0x01 | 0x04 | 0x08 | 0x10), "version gate")

    def unhealthy(r):
        if not r.get("status"):
            return False
        r["status"]["healthy"] = False
        r["status"]["exit"] = 1
        r["status"]["line1"] = "rift: scripting addition is NOT loaded"
    fault("the addition not loaded", unhealthy, "sa status")

    def verdict_zero(r):
        sock = _get(r, "switch", "unloaded", "socket")
        if not sock:
            return False
        sock["verdict_1"] -= 1
        sock["verdict_0"] += 1
        sock["landed"] -= 1
    fault("one SPACE_FOCUS refused", verdict_zero, "answered 1")

    def overshoot(r):
        rift = _get(r, "switch", "loaded", "rift")
        if not rift:
            return False
        rift["overshoot"] += 1
    fault("a switch under load overshot (a gesture on top of a teleport)", overshoot, "overshot")

    def gesture_fallback(r):
        auto = _get(r, "methods", "auto")
        if not auto:
            return False
        auto["sa_asked"] -= 1
    fault("auto fell back to the gesture once", gesture_fallback, "space_switch_method = auto")

    def gesture_asks(r):
        g = _get(r, "methods", "gesture")
        if not g:
            return False
        g["sa_asked"] = 1
    fault("gesture mode asked the addition", gesture_asks, "gesture")

    def dock_died(r):
        probes = _get(r, "forgotten", "probes")
        if not probes:
            return False
        probes[0]["dock_alive"] = False
    fault("Dock died on a forgotten desktop id", dock_died, "forgotten desktop")

    def slow_recovery(r):
        rec = r.get("recovery")
        if not rec or rec.get("healthy_s") is None:
            return False
        rec["healthy_s"] = 45.0
    fault("recovery took 45 s", slow_recovery, "healthy again within")

    def no_replay(r):
        sup = _get(r, "recovery", "supervisor")
        if not sup:
            return False
        sup["reapplied"] = False
    fault("the supervisor did not re-apply its settings", no_replay, "supervisor")

    def symbol_lost(r):
        syms = _get(r, "dock_log", "symbols") or _get(r, "recovery", "dock_log", "symbols")
        if not syms or "removeSpace" not in syms:
            return False
        syms["removeSpace"]["state"] = "missing"
    fault("removeSpace no longer found in Dock", symbol_lost, "removeSpace")

    def dock_up_on_fullscreen(r):
        steps = _get(r, "dock_visibility", "steps")
        if not steps:
            return False
        for s in steps:
            if s.get("expect") == "hidden":
                s["seen"] = "visible"
                return None
        return False
    fault("the Dock stayed up over a fullscreen space", dock_up_on_fullscreen, "the Dock is hidden")

    def stale_not_reported(r):
        s = r.get("sudoers")
        if not s:
            return False
        s["copy_resigned"] = "current"
    fault("a rebuilt binary reads the pin as current", stale_not_reported, "re-signed")

    def order_disagrees(r):
        checks = _get(r, "desktop_move", "checks")
        if not checks:
            return False
        checks[0]["ok"] = False
    fault("Dock's order disagrees with the window server's", order_disagrees, "SA-12")

    def crash_unrecovered(r):
        steps = [st for st in _get(r, "space_crash", "steps") or [] if st.get("crashed")]
        if not steps:
            return False
        steps[0]["supervisor"]["reapplied"] = False
    fault("after a Dock crash the supervisor did not bring the addition back", crash_unrecovered,
          "after Dock crashed in the space sequence")

    def new_crash(r):
        steps = _get(r, "space_crash", "steps") or []
        if not steps or any(st.get("crashed") for st in steps):
            return False
        steps[-1]["crashed"] = True
        steps[-1]["recovery"] = {"healthy_s": 2.0}
        steps[-1]["supervisor"] = {"stopped": True, "asked_back": True, "reapplied": True}
    fault("Dock crashed in the space sequence where it had not", new_crash, "Dock survives the space_target")

    def slower(r):
        lat = _get(r, "switch", "unloaded", "rift", "latency_ms")
        if not lat:
            return False
        lat["p90"] = lat["p90"] * 3 + 100
    fault("switches three times slower", slower, "rose")
    return out
