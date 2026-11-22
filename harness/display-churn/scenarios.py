"""
Display-churn scenarios the VM battery lacks, registered into chaos.py's own
SCENARIOS with its own decorator, so they run through the same machinery as
the rest of the battery: the same reset between scenarios, the same baseline,
the same matrix over `displaced_windows`.

Each one is the reproduction for an entry of docs/regression-catalogue.md's
DC area that no scenario exercised, and each asserts the flight-recorder acts
that entry names, not only the state the churn leaves behind: a record that
silently stopped being taken leaves exactly the state macOS would have left
on its own often enough to pass `check_full` (see observe.py).

What each scenario does in `float` and `tile`: those modes keep no record, so
the record's own assertions do not apply there. Each still runs its churn and
checks what those modes guarantee (DC-02, DC-03) plus the state invariants,
and asserts that none of the record's acts appeared -- if they did, the mode
switch had not taken and the cell measured `spaces` twice.

Guest only, Python 3.9, standard library. Do not edit scripts/chaos.py for
any of this; other harnesses import it.
"""
import calendar
import json
import re
import time

import chaos
from chaos import Violation, rift, rift_exec, settle, sh, snapshot
import observe

# Fault injections, by name, filled in by `run.py selftest`. Each one makes a
# scenario do the thing its catalogue entry says rift must survive, the wrong
# way round, so the scenario can be seen to fail before its passes are
# trusted (docs/vm-harness.md, "Traps in writing scenarios").
FAULTS = set()

# The scenarios this module adds, in the order they were registered.
NEW = []

# display_record.rs: a placement younger than this after the window server
# last moved windows for a display change is taken for the window server's.
PLACEMENT_AFTER_CHURN = 30.0
# display_archive.rs: a desktop gone within this long of the same is taken for
# macOS reaping it, not for the user destroying it.
REAP_AFTER_CHURN = 30.0
# display_record.rs: how long a display the window server stopped listing is
# waited for, aged only while reports arrive.
GIVE_UP_ON_DISPLAY = 120.0

LOG = "/tmp/rift.err"


def scenario(name, doc, covers, faults=()):
    """`chaos.scenario`, plus the catalogue ids the scenario covers and the
    faults that must make it fail."""
    def wrap(fn):
        fn.covers = tuple(covers)
        fn.faults = tuple(faults)
        chaos.scenario(name, doc=doc)(fn)
        NEW.append(name)
        return fn
    return wrap


# ------------------------------------------------------------------ helpers

def mode_now() -> str:
    mode = chaos.current_displaced_mode().split()[0]
    return mode if mode in ("spaces", "float", "tile") else "spaces"


def displays() -> list:
    return rift("displays") or []


def by_uuid(ds, uuid):
    return next((d for d in ds or [] if d.get("uuid") == uuid), None)


def laptop(ds=None):
    """The guest's own display. Its CoreGraphics id is 1 for the life of the
    guest, which is what `chaos.bring_windows_to_the_laptop` relies on too."""
    return next((d for d in (displays() if ds is None else ds)
                 if int(d.get("screen_id", -1)) == 1), None)


def desktops(d) -> list:
    return list((d or {}).get("space_ids") or [])


def owner(ds, sid):
    return next((d for d in ds or [] if sid in desktops(d)), None)


def home_of(snap, ident):
    rec = snap["windows"].get(str(ident))
    return rec[0] if rec else None


def off_display(snap, idents, uuid) -> list:
    """Of `idents`, the ones not on a desktop the display `uuid` lists. By
    uuid: the probe gets a new CoreGraphics id at every attach."""
    owned = set(desktops(by_uuid(snap["displays"], uuid)))
    return [i for i in idents if home_of(snap, i) not in owned]


def together(snap, idents) -> bool:
    homes = {home_of(snap, i) for i in idents}
    return len(homes) == 1 and None not in homes


def where(snap, idents) -> dict:
    return {i: (snap["windows"].get(i) or ("?", "?"))[:2] for i in idents}


def wait_until(wall: float) -> None:
    left = wall - time.time()
    if left > 0:
        time.sleep(left)


def poll(fn, timeout: float, every: float = 0.5):
    end = time.time() + timeout
    while True:
        value = fn()
        if value or time.time() >= end:
            return value
        time.sleep(every)


def pointer_on(d) -> None:
    """`space create` and `space destroy` act on the desktop under the
    pointer (`space_target = "pointer"`), not on the menu bar's."""
    f = (d or {}).get("frame") or {}
    o, sz = f.get("origin", {}), f.get("size", {})
    sh(f"{chaos.BIN}/mtool move {o.get('x', 0) + sz.get('width', 0) / 2:.0f} "
       f"{o.get('y', 0) + sz.get('height', 0) / 2:.0f}")
    time.sleep(0.5)


def window(ident):
    """rift's own description of a window, looked for on every desktop:
    unfiltered `query windows` answers for one display's shown desktop only."""
    for sid in chaos.all_space_ids(displays()):
        for w in rift("windows", "--space-id", str(sid)) or []:
            if str(w.get("window_server_id")) == str(ident):
                return w
    return None


def order_of(sid, idents=None) -> list:
    """A shown desktop's leaves, left to right, as window-server ids (rift's
    `idx` is the window-server id). `query layout` answers only for a desktop
    some display is showing, so asking about a hidden one is a harness fault,
    and says so."""
    shape = chaos.tree_shape(sid)
    if shape.get("absent"):
        raise Violation(f"desktop {sid} has no readable tree -- `query layout` answers "
                        "only for a shown desktop (harness)")
    leaves = [leaf.split(":")[-1] for leaf in chaos.leaf_order(shape)]
    return [x for x in leaves if idents is None or x in idents]


def show(sid) -> None:
    if not chaos.show_desktop(sid):
        raise Violation(f"could not show desktop {sid} (harness)")


def make_desktop(d) -> int:
    """A desktop made on display `d` the way a user makes one: `space
    create` with the pointer there. It shows the desktop it makes."""
    before = set(desktops(by_uuid(displays(), d["uuid"])))
    pointer_on(d)
    rift_exec("space create")
    made = poll(lambda: [s for s in desktops(by_uuid(displays(), d["uuid"])) if s not in before],
                6)
    if not made:
        raise Violation("`space create` made no desktop -- it needs the scripting addition "
                        "(check `rift sa status`) (harness)")
    settle(2)
    return made[0]


def destroy_desktop(sid) -> bool:
    """Destroy one desktop as a user does: shown, pointer on its display,
    `space destroy`. One at a time and never in bulk (docs/vm-harness.md)."""
    d = owner(displays(), sid)
    if d is None:
        return False
    show(sid)
    pointer_on(by_uuid(displays(), d["uuid"]))
    rift_exec("space destroy")
    return bool(poll(lambda: sid not in chaos.all_space_ids(displays()), 6))


def desktop_of(ident):
    """The desktop rift lists the window on."""
    for sid in chaos.all_space_ids(displays()):
        if any(str(w.get("window_server_id")) == str(ident)
               for w in rift("windows", "--space-id", str(sid)) or []):
            return sid
    return None


def move_window_to(ident, sid) -> bool:
    """`space move-window` without `--follow`: the window goes, the display
    stays where it is. It moves the focused window, and focusing a window on
    a desktop nobody is showing does not bring that desktop forward (seen
    live: the move went nowhere), so the window's own desktop is shown
    first."""
    src = desktop_of(ident)
    if src is not None and not any(d.get("space") == src for d in displays()):
        show(src)
    w = window(ident)
    if w is None or not chaos.focus(w):
        return False
    time.sleep(0.8)
    order = chaos.all_space_ids(displays())
    if sid not in order:
        return False
    rift_exec(f"space move-window {order.index(sid) + 1}")
    return bool(poll(lambda: any(str(x.get("window_server_id")) == str(ident)
                                 for x in rift("windows", "--space-id", str(sid)) or []), 5))


def plug_probe(settle_s: float = 4.0, **kw):
    """Plug the probe and return rift's view of it, found as the display that
    was not there before."""
    before = displays()
    chaos.plug(**kw)
    settle(settle_s)
    probe = chaos.probe_display(displays(), before)
    if probe is None:
        raise Violation("the probe attached but rift does not list it")
    return probe


def send_app(app, display, snap, label):
    """Every `app` window onto `display`'s shown desktop; returns the
    snapshot after and the windows that actually got there."""
    ids = [i for i, r in snap["windows"].items() if r[1] == app]
    for ident in ids:
        chaos.send_to_display(ident, int(display["screen_id"]), snap)
        time.sleep(1.0)
    settle(4)
    after = snapshot(label)
    owned = set(desktops(by_uuid(after["displays"], display["uuid"])))
    return after, [i for i in ids if home_of(after, i) in owned]


def swap(a, b) -> None:
    wa, wb = window(a), window(b)
    if wa is None or wb is None:
        raise Violation(f"cannot find windows {a} and {b} to swap (harness)")
    ida = json.dumps({"pid": wa["id"]["pid"], "idx": wa["id"]["idx"]})
    idb = json.dumps({"pid": wb["id"]["pid"], "idx": wb["id"]["idx"]})
    chaos.focus(wa)
    time.sleep(0.6)
    rift_exec(f"layout swap-windows '{ida}' '{idb}'")


def log_since(wall: float, needle: str) -> list:
    """Lines of rift's service log written since `wall` that contain
    `needle`. The log is stamped in UTC (memory rift-log-clocks)."""
    stamp = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{1,2}):(\d{2}):(\d{2})\.(\d+)")
    out = []
    try:
        with open(LOG, errors="replace") as fh:
            for line in fh:
                if needle not in line:
                    continue
                m = stamp.search(line)
                if not m:
                    continue
                y, mo, d, h, mi, s, frac = m.groups()
                t = calendar.timegm((int(y), int(mo), int(d), int(h), int(mi), int(s), 0, 0, 0))
                if t + float("0." + frac) + 0.5 >= wall:
                    out.append(line.strip()[:400])
    except OSError:
        pass
    return out


def menu_bars() -> dict:
    """On-screen menu bars per display uuid, from the window server
    (`mbtool`, a guest helper). Moving a display's shown desktop to another
    display leaves two on the receiver (memory
    revived-return-sends-lg-desktops-to-laptop). Only a bar covering the
    display's own top edge exactly counts: the window server keeps a menu-bar
    window per desktop, sized for the display it was made on, and with a
    wider monitor at the origin a dozen of those sat inside its top strip and
    read as twelve menu bars (seen live)."""
    bars = []
    for line in sh(f"{chaos.BIN}/mbtool").splitlines():
        if not line.startswith("Window Server") or " on=1 " not in line:
            continue
        try:
            xy, wh = line.split(" on=1 ")[1].split()[:2]
            x, y = (float(v) for v in xy.split(","))
            w, _h = (float(v) for v in wh.split("x"))
        except ValueError:
            continue
        bars.append((x, y, w))
    counts = {}
    for d in displays():
        bounds = cg_bounds_of(d)
        if bounds is None:
            continue
        bx, by, bw, _bh = bounds
        counts[d["uuid"]] = sum(1 for x, y, w in bars
                                if abs(x - bx) <= 2 and abs(y - by) <= 2 and abs(w - bw) <= 2)
    return counts


# ------------------------------------------------------------ act assertions

def need(acts, label, why, ids, extra=""):
    """Fail unless `label` (an act kind, or `pass_done:Back` and the like)
    is among `acts`. The message names the catalogue ids, so a FAIL in a
    parity report says which guarantee went with it."""
    seen = [observe.label(k, d) for _, k, d in acts]
    if label not in seen:
        story = [observe.label(k, d) for _, k, d in acts if k in observe.SEQUENCE]
        raise Violation(f"observe: no `{label}` act {why} ({', '.join(ids)}); "
                        f"the record did {compact(story)}{extra}")


def refuse(acts, kinds, why, ids):
    """Fail if any of `kinds` is among `acts`."""
    bad = [observe.label(k, d) for _, k, d in acts if k in kinds]
    if bad:
        raise Violation(f"observe: {compact(bad)} {why} ({', '.join(ids)})")


def compact(labels) -> str:
    out, last, n = [], None, 0
    for label in list(labels) + [None]:
        if label == last:
            n += 1
            continue
        if last is not None:
            out.append(last if n == 1 else f"{last}x{n}")
        last, n = label, 1
    return "[" + ", ".join(out[:24]) + (", ..." if len(out) > 24 else "") + "]"


def no_record_acts(acts, mode, ids) -> None:
    """In `float` and `tile` the record must not exist at all: seeing its
    acts means the mode switch did not take."""
    refuse(acts, observe.SPACES_ONLY,
           f"in displaced_windows = {mode}, which keeps no record -- the mode switch did "
           "not take, and this cell measured spaces", ids)


def settled_state(snap, phase) -> None:
    """The state invariants that need no reference snapshot."""
    chaos.check_display_count(snap, phase)
    chaos.check_no_limbo(phase)
    chaos.check_on_screen(snap, phase)
    chaos.check_frames(snap, phase)
    chaos.check_frames_within_display(snap, phase)


def check_away_state(away, mode, moved, stayed, stayed_order, phase="probe away") -> None:
    """What each mode promises while the display is away, for the windows
    that were on it (`moved`) and the survivor's own (`stayed`, which were in
    `stayed_order` on the survivor's shown desktop before the departure).

    spaces (DC-01): the departed windows keep a desktop of their own, apart
    from the survivor's. float (DC-02): they float on the survivor and its
    own tree is left as it was. tile (DC-03): they join the survivor's tree,
    side by side."""
    lap = laptop(away["displays"])
    shown = lap.get("space") if lap else None
    gone = [i for i in moved + stayed if i not in away["windows"]]
    if gone:
        raise Violation(f"{phase}: {len(gone)} window(s) on no desktop at all {gone}")
    if mode == "spaces":
        if not together(away, moved):
            raise Violation(f"{phase}: the departed display's windows were split up "
                            f"{where(away, moved)} (DC-01)")
        if home_of(away, moved[0]) in {home_of(away, i) for i in stayed}:
            raise Violation(f"{phase}: the departed display's windows were merged with the "
                            f"survivor's {where(away, moved + stayed)} (DC-01)")
        return
    if mode == "float":
        tiled = [i for i in moved if away["windows"][i][2]]
        if tiled:
            raise Violation(f"{phase}: under displaced_windows = float the departed windows "
                            f"must float; {tiled} are tiled (DC-02)")
        if shown is not None and all(home_of(away, i) == shown for i in stayed):
            now = order_of(shown, stayed)
            if now != stayed_order:
                raise Violation(f"{phase}: under displaced_windows = float the survivor's tree "
                                f"must not be reshaped; {stayed_order} -> {now} (DC-02)")
        return
    if mode == "tile" and shown is not None and all(home_of(away, i) == shown for i in moved):
        leaves = order_of(shown)
        at = [leaves.index(i) for i in moved if i in leaves]
        if len(at) != len(moved):
            raise Violation(f"{phase}: under displaced_windows = tile the departed windows must "
                            f"join the survivor's tree; leaves {leaves}, departed {moved} (DC-03)")
        if max(at) - min(at) != len(at) - 1:
            raise Violation(f"{phase}: under displaced_windows = tile the departed windows must "
                            f"join as one cluster; leaves {leaves}, departed {moved} (DC-03)")


def fault_note(name) -> None:
    if FAULTS:
        print(f"    (fault injected: {', '.join(sorted(FAULTS))}; {name} should FAIL)",
              flush=True)


def note(text) -> None:
    print(f"      {text}", flush=True)


def tidy(what, fn) -> None:
    """A clean-up step after the verdicts. It must never replace the verdict
    with its own failure, so it only says what went wrong."""
    try:
        fn()
    except Exception as exc:          # noqa: BLE001 -- reported, not hidden
        note(f"(clean-up: could not {what}: {type(exc).__name__}: {exc})")


def tiled_on(snap, sid, app=None) -> list:
    return [i for i, r in snap["windows"].items()
            if r[0] == sid and r[2] and (app is None or r[1] == app)]


def cg_size(display_id):
    """A display's full CoreGraphics size, menu bar and Dock included."""
    for line in sh(f"{chaos.DTOOL} list").splitlines():
        parts = line.split()
        if parts and parts[0] == str(display_id) and "@" in parts[1]:
            w, h = parts[1].split("@")[0].split("x")
            return int(float(w)), int(float(h))
    return None


# --------------------------------------------------------- the scenarios
#
# Every one starts from the reset's state: a fresh rift with no record, the
# five test windows tiled on the laptop's shown desktop, and no probe.

@scenario("edit-while-away",
          doc="reorder, make a desktop and move a window there while a display is away; "
              "all of it stands after the return",
          covers=("DC-53", "DC-25", "DC-20", "DC-01", "DC-02", "DC-03"),
          faults=("record-off", "edit-too-soon"))
def s_edit_while_away(base):
    """DC-53: what the user did while a display was away still stands after
    it returns. The record cannot tell a reordering the user asked for from
    one a reshuffle made -- the same windows in a different order -- so it
    notes the layout commands rift ran (DC-25), and files a window placed on
    another desktop once the window server has been quiet for
    `PLACEMENT_AFTER_CHURN` (`record_edit`, DC-20). Only unit tests covered
    any of it: no scenario changed anything while a display was away.

    The edits wait out `PLACEMENT_AFTER_CHURN`, as a user's would. The
    `edit-too-soon` fault makes them inside it, where a placement is the
    window server's by definition, and the moved window must then be sent
    back at the return -- so the scenario has to fail.
    """
    fault_note("edit-while-away")
    mode = mode_now()
    probe = plug_probe()
    att = snapshot("attached")
    att, safari = send_app("Safari", probe, att, "attached, Safari on the probe")
    if not safari:
        raise Violation("edit-while-away: no Safari window reached the probe (setup)")
    home = laptop(att["displays"]).get("space")
    te = tiled_on(att, home, "TextEdit")
    if len(te) < 3:
        raise Violation(f"edit-while-away: need three tiled TextEdits on the laptop's desktop "
                        f"{home}, have {where(att, te)} (setup)")
    recorded = order_of(home, te)
    a, b, c = recorded[:3]
    made = None
    too_soon = "edit-too-soon" in FAULTS
    t_unplug = observe.mark()
    try:
        chaos.unplug()
        # Under the fault the window is moved inside CHURN_SETTLE (ten
        # seconds from the record's last sight of a reshuffle), which no
        # clock of the window server's can override, so no settling here.
        settle(1 if too_soon else 6)
        away = snapshot("probe away")
        check_away_state(away, mode, safari, te, recorded)
        if not too_soon:
            wait_until(t_unplug + PLACEMENT_AFTER_CHURN + 3.0)
        here = home_of(away, a)
        # Edit one: a desktop made while away, and a window moved onto it.
        made = make_desktop(laptop())
        t_move = observe.mark()
        if not move_window_to(c, made):
            raise Violation(f"edit-while-away: could not move {c} onto desktop {made}, made "
                            "while away (harness)")
        note(f"moved {c} onto desktop {made} {time.time() - t_unplug:.1f}s after the unplug")
        settle(2)
        if laptop().get("space") != here:
            show(here)
        # Edit two: a layout command swaps two of the survivor's windows.
        swap(a, b)
        settle(1.5)
        if order_of(here, [a, b]) != [b, a]:
            raise Violation(f"edit-while-away: `layout swap-windows` did not swap {a} and {b} "
                            f"(order now {order_of(here)}) (harness)")
        user_order = order_of(here, [a, b])
        t_replug = observe.mark()
        probe = plug_probe(settle_s=8)
        back = snapshot("probe back")
        d = observe.Dump().require()
        if mode == "spaces":
            departure = d.since(t_unplug, until=t_replug)
            need(departure, "record", "at the departure", ("DC-01",))
            need(departure, "record_members", "at the departure", ("DC-31",))
            edits = [x for x in observe.details(d.since(t_move, until=t_replug), "record_edit")
                     if isinstance(x, list) and x and str(x[0]) == str(c)]
            if not edits:
                seen = [observe.label(k, x) for _, k, x in d.since(t_move, until=t_replug)
                        if k in observe.SEQUENCE]
                raise Violation(f"observe: no `record_edit` for {c}, moved onto desktop {made} "
                                f"while away (DC-53, DC-20); saw {compact(seen)}")
            ret = d.since(t_replug)
            need(ret, "reconcile", "at the return", ("DC-01",))
            need(ret, "pass_done:Back", "at the return", ("DC-01",))
        else:
            no_record_acts(d.since(t_unplug), mode, ("DC-02", "DC-03"))
        lap = laptop(back["displays"])
        if home_of(back, c) != made:
            raise Violation(f"edit-while-away: the window moved while away did not stay where "
                            f"the user put it: {c} is on {home_of(back, c)}, was put on {made} "
                            "(DC-53)")
        if made not in desktops(lap):
            raise Violation(f"edit-while-away: the desktop made while away ({made}) is no "
                            f"longer the laptop's: laptop has {desktops(lap)} (DC-53)")
        if not together(back, [a, b]):
            raise Violation(f"edit-while-away: the survivor's windows were split up "
                            f"{where(back, [a, b])} (DC-53)")
        now_home = home_of(back, a)
        if lap.get("space") != now_home:
            show(now_home)
        now = order_of(now_home, [a, b])
        if now != user_order:
            raise Violation(f"edit-while-away: the order the user gave the laptop's desktop "
                            f"while away was not kept: {user_order} -> {now} (the departure's "
                            f"was {[a, b]}) (DC-53, DC-25)")
        if off_display(back, safari, probe["uuid"]) or not together(back, safari):
            raise Violation(f"edit-while-away: the probe's windows did not all go back to it "
                            f"together {where(back, safari)} (DC-01)")
        settled_state(snapshot("probe back, laptop shown"), "edit-while-away back")
        if mode == "spaces":
            # `space restore-departure` puts a desktop rearranged while away
            # back the way the departure left it, on demand (DC-53).
            chaos.focus(window(a))
            time.sleep(0.6)
            rift_exec("space restore-departure")
            settle(2)
            restored = order_of(now_home)
            if [x for x in restored if x in (a, b)] != [a, b]:
                raise Violation(f"edit-while-away: `space restore-departure` did not put the "
                                f"departure's order back: leaves {restored}, departure "
                                f"{[a, b]} (DC-53)")
            if c in restored or home_of(snapshot("restored"), c) != made:
                raise Violation(f"edit-while-away: `space restore-departure` pulled {c} back "
                                f"from desktop {made} (leaves {restored}) (DC-53)")
    finally:
        def home_again():
            snap = snapshot("tidy")
            if made is not None and home_of(snap, c) == made:
                move_window_to(c, home_of(snap, a))

        def unmake():
            if made is not None and made in chaos.all_space_ids(displays()) \
                    and not rift("windows", "--space-id", str(made)):
                destroy_desktop(made)
        tidy("bring the moved window home", home_again)
        tidy("destroy the desktop made while away", unmake)


def standin_cycle(name, destroy_at, expect_forget, ids):
    """Unplug with windows on the probe, so macOS destroys the probe's shown
    desktop and the settle makes the survivor a stand-in for it (DC-15);
    destroy the stand-in `destroy_at` seconds after the unplug; replug.

    Who removed the desktop decides what the record must do: the user,
    once the window server has been quiet for `REAP_AFTER_CHURN`, and the
    record forgets the stand-in, the desktop it stood for and the windows
    filed on either (DC-11); macOS 27's reaper, seconds after the
    reconfiguration, and the record must not notice (DC-14). From rift's
    side the two differ only in timing -- `space destroy` and the reaper
    both just make a desktop vanish -- which is what lets one scenario be
    the other's fault injection."""
    mode = mode_now()
    probe = plug_probe()
    att = snapshot("attached")
    att, safari = send_app("Safari", probe, att, "attached, Safari on the probe")
    if not safari:
        raise Violation(f"{name}: no Safari window reached the probe (setup)")
    home = laptop(att["displays"]).get("space")
    te = tiled_on(att, home, "TextEdit")
    stayed_order = order_of(home, te)
    listed = set(chaos.all_space_ids(att["displays"]))
    t_unplug = observe.mark()
    chaos.unplug()
    settle(2)
    away = snapshot("probe away")
    if mode != "spaces":
        check_away_state(away, mode, safari, te, stayed_order)
        t_replug = observe.mark()
        probe = plug_probe(settle_s=8)
        back = snapshot("probe back")
        d = observe.Dump().require()
        no_record_acts(d.since(t_unplug), mode, ids)
        if off_display(back, safari, probe["uuid"]) or not together(back, safari):
            raise Violation(f"{name}: the probe's windows did not all go back to it together "
                            f"{where(back, safari)} (DC-02, DC-03)")
        settled_state(back, f"{name} back")
        note(f"(displaced_windows = {mode} keeps no record and makes no stand-in; "
             "checked the mode's own return only)")
        return
    lap = laptop(away["displays"])
    stand_in = next((home_of(away, i) for i in safari
                     if home_of(away, i) in desktops(lap) and home_of(away, i) not in listed),
                    None)
    if stand_in is None or not together(away, safari):
        raise Violation(f"{name}: no stand-in desktop holds the probe's windows after the "
                        f"unplug ({where(away, safari)}; desktops before the unplug "
                        f"{sorted(listed)}, laptop now {desktops(lap)}) -- either macOS kept "
                        "the probe's desktop, and there is nothing to destroy, or the settle "
                        "made none (DC-15)")
    made_lines = log_since(t_unplug, "Made the survivor a desktop")
    note(f"stand-in {stand_in} for the probe's desktop; {made_lines[:1]}")
    wait_until(t_unplug + destroy_at)
    t_destroy = observe.mark()
    if stand_in not in chaos.all_space_ids(displays()):
        if expect_forget:
            raise Violation(f"{name}: macOS reaped the stand-in {stand_in} on its own, "
                            f"{time.time() - t_unplug:.0f}s after the unplug, before the user "
                            "could destroy it -- this run measured DC-14's case, not DC-11's")
        note(f"macOS reaped the stand-in {stand_in} itself")
    elif not destroy_desktop(stand_in):
        raise Violation(f"{name}: `space destroy` did not remove the stand-in {stand_in} "
                        "(harness)")
    took = time.time() - t_unplug
    note(f"stand-in gone by {took:.1f}s after the unplug (destroy asked at "
         f"{t_destroy - t_unplug:.1f}s; {'past' if took >= REAP_AFTER_CHURN else 'inside'} "
         "REAP_AFTER_CHURN)")
    settle(3)
    # Where the destroy put the stand-in's windows is the reference for what
    # follows, so wait until macOS has put them somewhere at all.
    gone = poll(lambda: (lambda snap: snap if all(i in snap["windows"] for i in safari) else None)(
        snapshot("stand-in destroyed")), 8, every=1.0) or snapshot("stand-in destroyed")
    note(f"after the destroy the stand-in's windows are on {where(gone, safari)}")
    t_replug = observe.mark()
    probe = plug_probe(settle_s=8)
    back = snapshot("probe back")
    d = observe.Dump().require()
    need(d.since(t_unplug, until=t_destroy), "record", "at the departure", ("DC-01",))
    need(d.since(t_unplug, until=t_destroy), "settle", "after the departure", ("DC-15",))
    forgets = [x for x in observe.details(d.since(t_destroy, until=t_replug), "record_forget")
               if isinstance(x, list) and x and x[0] == stand_in]
    if expect_forget:
        if not forgets:
            seen = [observe.label(k, x) for _, k, x in d.since(t_destroy, until=t_replug)
                    if k in observe.SEQUENCE]
            raise Violation(f"observe: no `record_forget` for the stand-in {stand_in} the "
                            f"user destroyed {took:.0f}s after the unplug (DC-11); between the "
                            f"destroy and the replug rift did {compact(seen)}")
        need(d.since(t_replug), "pass_done:Back", "at the return", ("DC-01",))
        # Forgotten means left where the user's destroy put them: the return
        # must not drag them back to the probe or to a stand-in made again.
        group_then = chaos.grouping(gone["windows"], set(safari + te))
        group_now = chaos.grouping(back["windows"], set(safari + te))
        if group_then != group_now:
            raise Violation(f"{name}: the windows of the destroyed stand-in did not stay where "
                            f"the destroy left them: {where(gone, safari + te)} -> "
                            f"{where(back, safari + te)} (DC-11)")
        if not off_display(back, safari, probe["uuid"]):
            raise Violation(f"{name}: the record forgot the stand-in's windows, yet the return "
                            f"sent them to the probe {where(back, safari)} (DC-11)")
        again = log_since(t_destroy, "Made the survivor a desktop")
        if again:
            raise Violation(f"{name}: a stand-in was made again after the user destroyed one: "
                            f"{again[:2]} (DC-11)")
        before = [s for s in desktops(laptop(gone["displays"]))]
        after = [s for s in desktops(laptop(back["displays"])) if s in before]
        if after != [s for s in before if s in after]:
            raise Violation(f"{name}: the return reordered the laptop's desktops "
                            f"{before} -> {desktops(laptop(back['displays']))} (DC-11)")
    else:
        if forgets:
            raise Violation(f"{name}: the record forgot the stand-in {stand_in}, gone "
                            f"{took:.1f}s after the reconfiguration -- inside "
                            f"REAP_AFTER_CHURN that is macOS reaping it, not the user (DC-14)")
        ret = d.since(t_replug)
        need(ret, "reconcile", "at the return", ("DC-14", "DC-01"))
        need(ret, "pass_done:Back", "at the return", ("DC-14", "DC-01"))
        if off_display(back, safari, probe["uuid"]) or not together(back, safari):
            raise Violation(f"{name}: the record should have outlived the reap and put the "
                            f"probe's windows back on it together: {where(back, safari)} "
                            "(DC-14)")
    settled_state(back, f"{name} back")


@scenario("standin-destroyed",
          doc="the user destroys the survivor's stand-in desktop while a display is away",
          covers=("DC-11", "DC-15", "DC-10", "DC-36"),
          faults=("record-off", "destroy-too-soon"))
def s_standin_destroyed(base):
    """DC-11, the VM half: the record forgets a stand-in the user destroys
    while the display is away. Its wake half (the recheck at the next wake
    making the stand-in again) needs a wake, and belongs to the standby-lock
    harness; what this checks instead is that nothing makes it again and the
    return leaves the destroy's result alone. `destroy-too-soon` destroys it
    inside `REAP_AFTER_CHURN`, where rift must take it for the reaper and not
    forget, so the `record_forget` assertion has to fail."""
    fault_note("standin-destroyed")
    standin_cycle("standin-destroyed",
                  8.0 if "destroy-too-soon" in FAULTS else REAP_AFTER_CHURN + 4.0,
                  True, ("DC-11",))


@scenario("reaped-standin",
          doc="the survivor's stand-in vanishes seconds after the unplug, as macOS 27 reaps them",
          covers=("DC-14", "DC-15", "DC-01"),
          faults=("record-off", "destroy-too-late"))
def s_reaped_standin(base):
    """DC-14: macOS 27 reaps desktops 3 to 11 s after a reconfiguration,
    rift's stand-in included (3.56 s on the developer's machine), and the
    record used to read that as the user destroying it and throw itself
    away, so the return restored nothing. The guard asks the window server
    when it last moved windows for a reconfiguration. The guess that making
    a desktop and filling it in one pass dodges the reaper has never been
    checked live; this does the reaper's part by hand at about five seconds.
    `destroy-too-late` does it past `REAP_AFTER_CHURN`, where it is the
    user's and the record does forget, so the return assertion has to fail."""
    fault_note("reaped-standin")
    standin_cycle("reaped-standin",
                  REAP_AFTER_CHURN + 4.0 if "destroy-too-late" in FAULTS else 5.0,
                  False, ("DC-14",))


def rect(frame) -> tuple:
    o, sz = (frame or {}).get("origin", {}), (frame or {}).get("size", {})
    return (o.get("x", 0), o.get("y", 0), sz.get("width", 0), sz.get("height", 0))


def share_on(frame, screen) -> float:
    x, y, w, h = frame
    sx, sy, sw, sh_ = screen
    if w <= 0 or h <= 0:
        return 0.0
    ix = max(0, min(x + w, sx + sw) - max(x, sx))
    iy = max(0, min(y + h, sy + sh_) - max(y, sy))
    return ix * iy / (w * h)


def overhang(frame, screen) -> float:
    x, y, w, h = frame
    sx, sy, sw, sh_ = screen
    return max(0, sx - x, sy - y, (x + w) - (sx + sw), (y + h) - (sy + sh_))


def cg_bounds_of(d):
    """The full CoreGraphics bounds of rift's display `d`: the one containing
    rift's visible frame, which is inset by the menu bar and the Dock."""
    fx, fy, fw, fh = rect(d.get("frame"))
    for bx, by, bw, bh in chaos.cg_display_bounds():
        if bx - 1 <= fx and fx + fw <= bx + bw + 1 and by - 1 <= fy and fy + fh <= by + bh + 1:
            return (bx, by, bw, bh)
    return None


def check_float_home(snap, ident, phase) -> None:
    """DC-50: a float rift places from its remembered frame lands on the
    screen showing its desktop, not at the global coordinates it had before
    the arrangement's origin moved."""
    rec = snap["windows"].get(ident)
    if rec is None:
        raise Violation(f"{phase}: the floated window {ident} is on no desktop at all")
    d = owner(snap["displays"], rec[0])
    if d is not None and d.get("space") != rec[0]:
        # The absence's desktop switching can leave its desktop hidden, and a
        # hidden desktop is not written to; showing it is what puts rift to
        # the test (seen live: skipped, desktop 48 hidden).
        show(rec[0])
        snap = snapshot(f"{phase}, the float's desktop shown")
        d = owner(snap["displays"], rec[0])
    if d is None or d.get("space") != rec[0]:
        note(f"(the floated window is on desktop {rec[0]}, which nothing shows; not judged)")
        return
    live = chaos.live_frames().get(ident)
    bounds = cg_bounds_of(d)
    if live is None or bounds is None:
        return
    share = share_on(live, bounds)
    if share < 0.97:
        raise Violation(f"{phase}: the float {ident} at {live} has only {share:.0%} of itself on "
                        f"the display showing its desktop {bounds} -- written from stale global "
                        "coordinates? (DC-50)")


@scenario("revived-return",
          doc="the home monitor is given up on while the laptop is in use, then comes back onto "
              "the blank desktop macOS mints for it",
          covers=("DC-17", "DC-18", "DC-19", "DC-50"),
          faults=("record-off",))
def s_revived_return(base):
    """`busy-absence`, asserted on its acts as well as its end state.

    busy-absence checks the give-up happened and that the monitor's windows
    came back. It leaves unasserted how they came back: the revival
    (`record_revived`, DC-18), and what a revived return must not do -- send
    the blank desktop macOS mints for the returning monitor to the laptop,
    which then anchored the monitor's own desktops there too and left two
    menu bars on the laptop (DC-19). And the float: the laptop's origin moves
    when the monitor takes over as main, so a float rift writes from a
    remembered frame lands at stale global coordinates (DC-50).

    The laptop goes to the monitor's left and lower at this guest's own
    width, not at busy-absence's fixed (-1502, 700), which assumes a laptop
    1502 wide and overlaps the monitor on a wider one."""
    fault_note("revived-return")
    mode = mode_now()
    floated = chaos.float_one()
    size = cg_size(1)
    if size is None:
        raise Violation("revived-return: dtool does not list display 1 (harness)")
    laptop_at = (-size[0], 700)
    made = None
    try:
        mon = chaos.attach("mon-home", **chaos.HOME_MONITOR)
        settle(6)
        chaos.arrange(mon, laptop_at)
        settle(4)
        at_home = snapshot("home")
        safari = [i for i, r in at_home["windows"].items() if r[1] == "Safari"]
        for ident in safari:
            chaos.send_to_display(ident, mon, at_home)
            time.sleep(1.0)
        settle(4)
        at_home = snapshot("home, Safari on the monitor")
        mon_uuid = (chaos.rift_display_for(mon, at_home) or {}).get("uuid")
        if not mon_uuid or off_display(at_home, safari, mon_uuid):
            raise Violation(f"revived-return: could not put the Safari windows on the monitor "
                            f"{where(at_home, safari)} (setup)")
        lap_uuid = laptop(at_home["displays"])["uuid"]
        bars_at_home = menu_bars().get(lap_uuid, 1)
        t_detach = observe.mark()
        chaos.detach("mon-home")
        settle(6)
        # Using the laptop is what ages the monitor's absence: the record
        # only counts it while reports arrive (DC-17), so switch desktops
        # throughout, as busy-absence does.
        if len(desktops(laptop())) < 2:
            made = make_desktop(laptop())
        cycle = desktops(laptop())
        deadline = time.time() + GIVE_UP_ON_DISPLAY + 30
        turn = 0
        while time.time() < deadline:
            chaos.show_desktop(cycle[turn % len(cycle)])
            turn += 1
            time.sleep(4)
        d = observe.Dump().require()
        gave_up = [x for x in observe.details(d.since(t_detach), "record_give_up")
                   if isinstance(x, list) and x and x[0] == mon_uuid]
        if mode == "spaces" and not gave_up:
            seen = [observe.label(k, x) for _, k, x in d.since(t_detach)
                    if k in observe.SEQUENCE]
            raise Violation(f"revived-return: the record never gave up on the monitor after "
                            f"{GIVE_UP_ON_DISPLAY + 30:.0f}s in use, so this tested nothing "
                            f"(DC-17); saw {compact(seen)}")
        listed_before = set(chaos.all_space_ids(displays()))
        # Counted here, after the absence and its desktop switching and just
        # before the return: the return is answerable only for a bar that
        # appears across it (seen live: two on the laptop after a revival
        # that moved no desktop at all, `desktop_moves=0`).
        bars_before = menu_bars().get(lap_uuid, 1)
        t_attach = observe.mark()
        mon = chaos.attach("mon-home", **chaos.HOME_MONITOR)
        settle(8)
        chaos.arrange(mon, laptop_at)
        settle(4)
        back = snapshot("home again")
        d = observe.Dump(spaces=True).require()
        ret = d.since(t_attach)
        arrived_with, shown_then = d.first_listing(t_attach, mon_uuid)
        # Only what macOS minted for the monitor: a desktop of the laptop's
        # that macOS handed the arriving main display (DC-34's case) is the
        # laptop's, and the return is right to send it back.
        minted = [s for s in arrived_with or [] if s not in listed_before]
        note(f"macOS gave the returning monitor {arrived_with}, showing {shown_then}; "
             f"minted for it {minted}")
        lap = laptop(back["displays"])
        if mode == "spaces":
            revived = [x for x in observe.details(ret, "record_revived")
                       if isinstance(x, dict) and x.get("display") == mon_uuid]
            if not revived:
                seen = [observe.label(k, x) for _, k, x in ret if k in observe.SEQUENCE]
                raise Violation(f"observe: no `record_revived` for the monitor the record gave "
                                f"up on (DC-18); saw {compact(seen)}")
            need(ret, "reconcile", "at the revived return", ("DC-18",))
            need(ret, "pass_done:Back", "at the revived return", ("DC-18",))
            own = [s for s in revived[0].get("desktops") or [] if s in desktops(lap)]
            if own:
                raise Violation(f"revived-return: the monitor's own desktops {own} stayed on the "
                                f"laptop {desktops(lap)} (DC-18)")
            taken = [s for s in minted if s in desktops(lap)]
            if taken:
                raise Violation(f"revived-return: the blank desktop macOS minted for the "
                                f"returning monitor ({taken}) was sent to the laptop "
                                f"{desktops(lap)} (DC-19)")
        else:
            no_record_acts(d.since(t_detach), mode, ("DC-17", "DC-18"))
        away = off_display(back, safari, mon_uuid)
        if away:
            raise Violation(f"revived-return: back home, {where(back, away)} did not return to "
                            "the monitor (DC-18)")
        # DC-19 by the catalogue's own signature: the return never moves a
        # desktop the returning monitor is showing, and never anchors a
        # desktop on one it has just sent to another display ("Sent a
        # desktop back ... after=X" with X itself just sent away). The menu
        # bars are reported, not judged: with a monitor arriving as main this
        # guest shows extra bars on the laptop with no desktop moved at all
        # (seen live: three before any revival, and two after one that moved
        # none, `desktop_moves=0`).
        bars = menu_bars()
        note(f"menu bars on the laptop: {bars_at_home} with the monitor home, {bars_before} "
             f"before the return, {bars.get(lap_uuid)} after it; on the monitor "
             f"{bars.get(mon_uuid)} after it")
        if mode == "spaces":
            moves = []
            for line in log_since(t_attach, "Sent a desktop back to the display it belongs to"):
                m = re.search(r"display=(\S+?),? desktop=(\d+), after=(\d+)", line)
                if m:
                    moves.append((m.group(1), int(m.group(2)), int(m.group(3))))
            shown_by_mon = {shown.get(mon_uuid) for _, _, shown in d.since_reports(t_attach)} - {None}
            took_shown = [mv for mv in moves if mv[1] in shown_by_mon]
            sent_away = {}
            for disp, desk, _ in moves:
                sent_away.setdefault(desk, disp)
            bad_anchor = [mv for mv in moves if mv[2] in sent_away and sent_away[mv[2]] != mv[0]]
            note(f"desktops sent back during the return {[(mv[1], mv[2]) for mv in moves]}; "
                 f"the monitor showed {sorted(shown_by_mon)}")
            if took_shown:
                raise Violation(f"revived-return: the return moved a desktop the returning monitor "
                                f"was showing: {took_shown} (DC-19)")
            if bad_anchor:
                raise Violation(f"revived-return: the return anchored a desktop on one it had just "
                                f"sent to another display: {bad_anchor} (DC-19)")
        check_float_home(back, floated, "revived-return home again")
        chaos.check_windows(at_home["windows"], back["windows"], "revived-return home again")
        settled_state(back, "revived-return home again")
    finally:
        tidy("put the display arrangement back", chaos.restore_arrangement)

        def unmake():
            if made is not None and made in chaos.all_space_ids(displays()) \
                    and not rift("windows", "--space-id", str(made)):
                destroy_desktop(made)
        tidy("destroy the desktop made to switch to", unmake)


def arrival_phase(name, mode, pre, lap_uuid, as_main):
    """Plug the probe with no record open and judge what the arrival
    record did. Returns the probe as rift lists it."""
    phase = "as main" if as_main else "secondary"
    home = by_uuid(pre["displays"], lap_uuid).get("space")
    mine = tiled_on(pre, home)
    if len(mine) < 4:
        raise Violation(f"{name} ({phase}): need four tiled windows on the laptop's desktop "
                        f"{home}, have {where(pre, mine)} (setup)")
    order = order_of(home, mine)
    t = observe.mark()
    probe = plug_probe(settle_s=6)
    if as_main and not chaos.is_main(int(probe["screen_id"])):
        raise Violation(f"{name}: the probe came back as a secondary display -- macOS did not "
                        "keep the arrangement, so this would test an ordinary arrival (setup)")
    att = snapshot(f"arrived ({phase})")
    d = observe.Dump().require()
    acts = d.since(t)
    if mode != "spaces":
        no_record_acts(acts, mode, ("DC-32",))
        settled_state(att, f"{name} ({phase})")
        return probe
    arrivals = [x for x in observe.details(acts, "record_arrival") if isinstance(x, dict)]
    if not arrivals:
        seen = [observe.label(k, x) for _, k, x in acts if k in observe.SEQUENCE]
        raise Violation(f"observe: no `record_arrival` when a display arrived with no record "
                        f"open ({phase}) (DC-32); saw {compact(seen)}")
    first = arrivals[0]
    if "skipped" in first or first.get("superseded_by_departure"):
        raise Violation(f"observe: the arrival was not recorded ({phase}): {first} (DC-32)")
    if (first.get("windows") or 0) < len(mine):
        raise Violation(f"observe: the arrival record holds {first.get('windows')} window(s); "
                        f"the laptop had {len(mine)} tiled ({phase}) (DC-32)")
    need(acts, "pass_done:Back", f"after the arrival ({phase})", ("DC-32",))
    p = by_uuid(att["displays"], probe["uuid"])
    note(f"{phase}: record_arrival {first}; the arriving display lists {desktops(p)} and "
         f"shows {p.get('space')}{' -- the laptop desktop ' + str(home) if home in desktops(p) else ''}")
    if p.get("space") is None or p.get("space") not in desktops(p):
        raise Violation(f"{name} ({phase}): the arriving display shows {p.get('space')}, not "
                        f"one of its own desktops {desktops(p)} (DC-33)")
    lap = by_uuid(att["displays"], lap_uuid)
    off = off_display(att, mine, lap_uuid)
    if off:
        raise Violation(f"{name} ({phase}): the laptop's windows {where(att, off)} ended up on "
                        f"the arriving display; the laptop has {desktops(lap)} (DC-34)")
    if not together(att, mine):
        raise Violation(f"{name} ({phase}): the laptop's windows were split up "
                        f"{where(att, mine)} (DC-32)")
    now_home = home_of(att, mine[0])
    if lap.get("space") != now_home:
        raise Violation(f"{name} ({phase}): the laptop shows {lap.get('space')}, not the "
                        f"desktop holding its windows ({now_home}) (DC-32)")
    now = order_of(now_home, mine)
    if now != order:
        raise Violation(f"{name} ({phase}): the laptop's tree came back changed: {order} -> "
                        f"{now} (DC-32)")
    settled_state(att, f"{name} ({phase})")
    return probe


@scenario("arrival-as-main",
          doc="a display arrives with no record open, then arrives again as main and takes the "
              "laptop's desktop",
          covers=("DC-32", "DC-33", "DC-34"),
          faults=("record-off",))
def s_arrival_as_main(base):
    """DC-32 and DC-34. Every battery scenario's first plug is an arrival
    with no record open -- the reset restarts rift -- and none asserts what
    the arrival record did about it. The second half is the case behind
    `arrival-takes-laptop-desktop`: a monitor macOS remembers as main
    arrives after a restart while undocked and is handed the laptop's shown
    desktop, by id alone or windows and all, and the laptop's windows must
    stay on the laptop either way. It is arranged the way it happens: the
    probe is made main while attached, so macOS remembers it as main for
    this display set; it leaves; rift restarts, which forgets the departure;
    it comes back."""
    fault_note("arrival-as-main")
    mode = mode_now()
    pre = snapshot("no record open")
    lap_uuid = laptop(pre["displays"])["uuid"]
    try:
        probe = arrival_phase("arrival-as-main", mode, pre, lap_uuid, as_main=False)
        chaos.make_main(int(probe["screen_id"]))
        settle(3)
        if not chaos.is_main(int(probe["screen_id"])):
            raise Violation("arrival-as-main: `dtool setmain` did not make the probe main (setup)")
        chaos.unplug()
        settle(6)
        # What a restart while undocked leaves: no record. The reset keeps
        # the arrangement macOS remembers for the probe (it only puts the
        # menu bar back while a second display is attached), so the probe
        # still comes back as main.
        restart_and_retile()
        pre2 = snapshot("fresh rift, no record open")
        arrival_phase("arrival-as-main", mode, pre2, lap_uuid, as_main=True)
    finally:
        # setmain is permanent and macOS remembers it per display set, so the
        # menu bar goes back to the laptop with the probe attached, as
        # become-main does -- or every later plug is an arrival as main.
        def arrangement_back():
            if chaos.display_count() < 2:
                chaos.plug()
                settle(4)
            chaos.make_main(1)
            settle(3)
            chaos.unplug()
            settle(4)
        tidy("hand the menu bar back to the laptop", arrangement_back)


@scenario("minted-litter",
          doc="a second monitor arrives while one is attached; what macOS mints is noted and "
              "retired, a desktop the user made is left",
          covers=("DC-22", "DC-23", "DC-36", "DC-05"),
          faults=("user-desktop-mid-churn",))
def s_minted_litter(base):
    """DC-22 by the route `per-path-guards-keep-missing-routes` found: the
    desktops macOS minted when a *second* monitor arrived were skipped,
    because the arrival record bows out when more than one display was
    already here ("more than one display was already here"), and that was
    the only place litter was noted. Litter is now noted from every report
    whose display set differs from the last (`litter_noted`), and destroyed
    once empty, unshown and not its display's only desktop
    (`litter_destroyed`). A desktop the user makes with the displays
    unchanged is theirs and stays. The VM may not mint a laptop desktop for
    a second monitor, as the developer's LG does; the arriving monitor's own
    is minted either way, and must be noted.

    `user-desktop-mid-churn` makes the user's desktop in the instant the
    second monitor arrives, where nothing can tell it from macOS's: it is
    noted and retired, and the scenario has to fail on it."""
    fault_note("minted-litter")
    user = None
    mid_churn = "user-desktop-mid-churn" in FAULTS
    try:
        home = laptop().get("space")
        if not mid_churn:
            user = make_desktop(laptop())
            show(home)
        pre = snapshot("before the dock")
        listed0 = set(chaos.all_space_ids(pre["displays"]))
        t1 = observe.mark()
        plug_probe()
        listed1 = set(chaos.all_space_ids(displays()))
        t2 = observe.mark()
        chaos.attach("mon-pair-b", width=2560, height=1440, serial=0x5a, wait=not mid_churn)
        if mid_churn:
            user = make_desktop(laptop())
            if not chaos.wait_for_displays(3, 12):
                raise Violation("minted-litter: the second monitor never attached (setup)")
            show(home)
        settle(8)
        s2 = snapshot("second monitor attached")
        listed2 = set(chaos.all_space_ids(s2["displays"]))
        minted = sorted((listed1 | listed2) - listed0 - {user})
        d = observe.Dump().require()
        arrivals = observe.details(d.since(t2), "record_arrival")
        noted = {x for x in observe.details(d.since(t1), "litter_noted") if isinstance(x, int)}
        note(f"first listed during the dock {minted}; noted as litter {sorted(noted)}; second "
             f"arrival's record {arrivals}")
        unnoted = [s for s in minted if s not in noted]
        if unnoted:
            raise Violation(f"observe: desktops first listed at a display change were never "
                            f"noted as litter: {unnoted} (noted {sorted(noted)}) (DC-22)")
        if not mid_churn and user in noted:
            raise Violation(f"observe: the desktop the user made with the displays unchanged "
                            f"({user}) was noted as litter (DC-22)")
        chaos.check_windows(pre["windows"], s2["windows"], "second monitor attached")
        chaos.detach("mon-pair-b")
        settle(6)
        chaos.unplug()
        settle(6)

        def leftovers():
            ds = displays()
            left = []
            for s in minted:
                dd = owner(ds, s)
                if dd is None or dd.get("space") == s or len(desktops(dd)) < 2:
                    continue
                if not rift("windows", "--space-id", str(s)):
                    left.append(s)
            return left
        poll(lambda: not leftovers(), 20)
        left = leftovers()
        if left:
            raise Violation(f"minted-litter: desktops macOS minted for the dock were left behind "
                            f"empty and unshown: {left} (DC-22, DC-23)")
        if user not in chaos.all_space_ids(displays()):
            destroyed = observe.details(observe.Dump().since(t1), "litter_destroyed")
            raise Violation(f"minted-litter: the desktop the user made ({user}) was destroyed "
                            f"(litter_destroyed {destroyed}) (DC-22)")
        final = snapshot("undocked")
        chaos.check_no_desktop_leak(pre, final, "minted-litter")
        chaos.check_no_workspace_leak(pre, final, "minted-litter")
        chaos.check_full(pre, final, "minted-litter")
    finally:
        def unmake():
            if user is not None and user in chaos.all_space_ids(displays()) \
                    and not rift("windows", "--space-id", str(user)):
                destroy_desktop(user)
                show(home)
        tidy("destroy the user's desktop", unmake)
        tidy("detach the second monitor", lambda: chaos.detach("mon-pair-b", quiet=True))


def restart_and_retile() -> None:
    """A fresh rift with the test windows tiled again: chaos.py's own reset.
    A bare restart and one `tile_all` is not enough on this guest -- the
    first `tile_all` after a restart tiles two windows of six, which is why
    the reset relaunches the apps every time -- so the reset is the only
    restart a scenario can build on."""
    note(f"(restart: {chaos.reset_between_scenarios()})")


@scenario("treeless-desktop",
          doc="a window on a desktop rift has never shown rides through an unplug and replug",
          covers=("DC-31", "DC-35"),
          faults=("record-off", "no-pre-churn"))
def s_treeless_desktop(base):
    """DC-31 (memory departure-record-blind-to-treeless-desktops). The trees
    cover only desktops rift has shown, and a window on any other desktop is
    in none -- while reporting `is_floating: false`, so it looks tiled. The
    departure record was built from the trees and left such a window out, so
    a churn left it behind: 7 of 12 matrix failures once. Its home now comes
    from the pre-churn snapshot (`record_members` `from_homes`), never from a
    live reading.

    The pre-churn snapshot is taken when the first window leaves a tree
    ahead of the reconfiguration, so Safari goes onto the probe first, as in
    every other record scenario. The `no-pre-churn` fault leaves it off:
    with nothing leaving a tree there is no snapshot, the record is read from
    the trees alone, and the window must come up missing.

    In `spaces` the plug happens under `float`, and the mode goes back to
    `spaces` before the window is moved and the probe leaves. The arrival
    record a `spaces` plug takes restores a tree on every desktop of the
    laptop, so a desktop that was never shown has one by the departure and
    the window is in it -- seen live: recorded from the trees, `from_homes:
    0`, nothing exercised. `float` keeps no arrival record."""
    fault_note("treeless-desktop")
    mode = mode_now()
    lap = laptop()
    home = lap.get("space")
    made = None
    x = None
    if mode == "spaces":
        chaos.set_displaced_windows("float")
    try:
        spare = [s for s in desktops(lap)
                 if s != home and not rift("windows", "--space-id", str(s))]
        if not spare:
            # Made and shown once, so it has a tree; a fresh rift has never
            # shown it.
            made = make_desktop(lap)
            show(home)
            restart_and_retile()
            spare = [made]
        target = spare[0]
        pre = snapshot("before")
        home = laptop(pre["displays"]).get("space")
        te = tiled_on(pre, home, "TextEdit")
        if not te:
            raise Violation(f"treeless-desktop: no tiled TextEdit on the laptop's desktop {home} "
                            "(setup)")
        x = te[-1]
        probe = plug_probe()
        att = snapshot("attached")
        safari = []
        if "no-pre-churn" not in FAULTS:
            att, safari = send_app("Safari", probe, att, "attached, Safari on the probe")
            if not safari:
                raise Violation("treeless-desktop: no Safari window reached the probe (setup)")
        if mode == "spaces":
            chaos.set_displaced_windows("spaces")
        if laptop().get("space") != home:
            show(home)
        if not move_window_to(x, target):
            raise Violation(f"treeless-desktop: could not move {x} onto desktop {target} "
                            "(harness)")
        settle(2)
        xw = window(x) or {}
        note(f"{x} on desktop {target}, never shown: is_floating={xw.get('is_floating')} "
             f"is_tiled={xw.get('is_tiled')}")
        att = snapshot("attached, a window on a desktop never shown")
        t_unplug = observe.mark()
        chaos.unplug()
        settle(6)
        away = snapshot("probe away")
        d = observe.Dump().require()
        if mode == "spaces":
            members = [m for m in observe.details(d.since(t_unplug), "record_members")
                       if isinstance(m, dict)]
            if not members:
                raise Violation("observe: no `record_members` at the departure (DC-31)")
            m = members[0]
            note(f"record_members {m}")
            if x in [str(v) for v in m.get("missing") or []]:
                raise Violation(f"observe: the departure record does not account for {x}, on a "
                                f"desktop rift never showed: {m} (DC-31)")
            if not m.get("from_homes"):
                raise Violation(f"observe: no window's home came from the pre-churn snapshot "
                                f"({m}): either {x} was in a tree after all and this tested "
                                "nothing, or the snapshot's homes went unused (DC-31)")
        else:
            no_record_acts(d.since(t_unplug), mode, ("DC-31",))
        if home_of(away, x) != target:
            raise Violation(f"treeless-desktop: with the probe away, {x} left the desktop it "
                            f"was on: {target} -> {home_of(away, x)} (DC-31)")
        probe = plug_probe(settle_s=8)
        back = snapshot("probe back")
        if home_of(back, x) != target:
            raise Violation(f"treeless-desktop: after the return {x} is on {home_of(back, x)}, "
                            f"not the desktop it was on ({target}) (DC-31)")
        chaos.check_windows(att["windows"], back["windows"], "treeless-desktop back")
        if safari and (off_display(back, safari, probe["uuid"]) or not together(back, safari)):
            raise Violation(f"treeless-desktop: the probe's windows did not all go back to it "
                            f"together {where(back, safari)} (DC-01)")
        settled_state(back, "treeless-desktop back")
    finally:
        def home_again():
            if x is not None and home_of(snapshot("tidy"), x) != home:
                move_window_to(x, home)

        def unmake():
            if made is not None and made in chaos.all_space_ids(displays()) \
                    and not rift("windows", "--space-id", str(made)):
                destroy_desktop(made)
                show(home)

        def mode_back():
            if chaos.current_displaced_mode().split()[0] != mode:
                chaos.set_displaced_windows(mode)
        tidy("put displaced_windows back", mode_back)
        tidy("bring the moved window home", home_again)
        tidy("destroy the desktop made for it", unmake)


@scenario("mode-while-away",
          doc="the survivor's layout mode is switched while a display is away; the return keeps it",
          covers=("DC-08", "DC-13"),
          faults=("record-off",))
def s_mode_while_away(base):
    """DC-08: a layout mode switched while a display was away survives the
    return, because a change of mode counts as rearranging the desktop and
    the return leaves a rearranged desktop as the user left it. Unit-tested
    only; the merge's layout engine rework (PR 688) is what threatens it."""
    fault_note("mode-while-away")
    mode = mode_now()
    probe = plug_probe()
    att = snapshot("attached")
    att, safari = send_app("Safari", probe, att, "attached, Safari on the probe")
    if not safari:
        raise Violation("mode-while-away: no Safari window reached the probe (setup)")
    home = laptop(att["displays"]).get("space")
    te = tiled_on(att, home, "TextEdit")
    before_mode = chaos.tree_shape(home).get("mode")
    switched = False
    t_unplug = observe.mark()
    try:
        chaos.unplug()
        settle(6)
        here = home_of(snapshot("probe away"), te[0])
        if laptop().get("space") != here:
            show(here)
        rift_exec("workspace set-layout traditional")
        settle(2)
        switched = True
        if chaos.tree_shape(here).get("mode") != "traditional":
            raise Violation(f"mode-while-away: `workspace set-layout traditional` left desktop "
                            f"{here} in {chaos.tree_shape(here).get('mode')} (harness)")
        t_replug = observe.mark()
        probe = plug_probe(settle_s=8)
        back = snapshot("probe back")
        now_home = home_of(back, te[0])
        if laptop(back["displays"]).get("space") != now_home:
            show(now_home)
        now = chaos.tree_shape(now_home).get("mode")
        d = observe.Dump().require()
        if mode == "spaces":
            need(d.since(t_unplug, until=t_replug), "record", "at the departure", ("DC-01",))
            need(d.since(t_replug), "reconcile", "at the return", ("DC-01",))
        else:
            no_record_acts(d.since(t_unplug), mode, ("DC-08",))
        if now != "traditional":
            raise Violation(f"mode-while-away: the layout mode the user switched to while away "
                            f"did not survive the return: traditional -> {now} (was "
                            f"{before_mode} at departure) (DC-08)")
        if off_display(back, safari, probe["uuid"]) or not together(back, safari):
            raise Violation(f"mode-while-away: the probe's windows did not all go back to it "
                            f"together {where(back, safari)} (DC-01)")
        settled_state(back, "mode-while-away back")
    finally:
        def bsp_again():
            if switched:
                snap = snapshot("tidy")
                sid = home_of(snap, te[0])
                if sid is not None and laptop(snap["displays"]).get("space") != sid:
                    show(sid)
                rift_exec("workspace set-layout bsp")
                settle(1.5)
        tidy("set the layout back to bsp", bsp_again)


@scenario("relocation-before-plug",
          doc="windows macOS remembers on the probe are moved there before rift hears of the "
              "plug; none is taken for a resize",
          covers=("DC-44", "DC-45", "DC-56", "DC-42"),
          faults=())
def s_relocation_before_plug(base):
    """DC-44 (memory macos-relocates-windows-before-plug). As a display
    arrives, macOS moves the windows it remembers on it to their old spots
    about 100 ms before the reconfiguration reaches rift, with no
    transaction and no mouse; rift took those frames for the user dragging
    tile edges, moved a bsp edge off the screen and handed a neighbour a
    115 px slot. A frame moved as a whole is now not a resize
    (`resize_ignored_relocation`), and the window is laid back by the arrange
    after the change, never mid-change.

    So the survivor's tiles must end the cycle exactly where they started --
    a relocation read as a resize moves a split -- and nothing may overlap
    for a second outside a display change (DC-56). Frames written to a
    relocated window mid-change are counted and printed: the docs say never,
    the battery's own dumps show some, so the number goes to parity rather
    than to the verdict."""
    mode = mode_now()
    probe = plug_probe()
    att = snapshot("attached")
    att, safari = send_app("Safari", probe, att, "attached, Safari on the probe")
    if not safari:
        raise Violation("relocation-before-plug: no Safari window reached the probe (setup)")
    home = laptop(att["displays"]).get("space")
    te = tiled_on(att, home, "TextEdit")
    live_before = chaos.live_frames()
    t0 = observe.mark()
    with chaos.Sampler("relocation") as sampler:
        chaos.unplug()
        settle(6)
        probe = plug_probe(settle_s=8)
    back = snapshot("probe back")
    d = observe.Dump(outs=True).require()
    acts = d.since(t0)
    relocs = [x for x in observe.details(acts, "resize_ignored_relocation") if isinstance(x, list)]
    spans = [(a, b) for a, b in observe.churns(acts) if b is not None]
    moved = {str(r[0]) for r in relocs}
    mid = [(ms, idx) for ms, idx, _ in d.outs_since(t0)
           if str(idx) in moved and any(a <= ms <= b for a, b in spans)]
    note(f"{len(relocs)} relocation(s) recognised {relocs[:4]}; {len(mid)} frame(s) written to "
         f"them mid-change")
    if not relocs:
        raise Violation("observe: no `resize_ignored_relocation` across a replug of a display "
                        "macOS remembers windows on -- either macOS moved nothing, and this "
                        "tested nothing, or rift read the moves as something else (DC-44)")
    if mode in ("spaces", "float"):
        now_home = home_of(back, te[0])
        if laptop(back["displays"]).get("space") == now_home:
            live_after = chaos.live_frames()
            drift = {i: (live_before.get(i), live_after.get(i)) for i in te
                     if live_before.get(i) and live_after.get(i)
                     and max(abs(p - q) for p, q in zip(live_before[i], live_after[i])) > 3}
            if drift:
                raise Violation(f"relocation-before-plug: the laptop's tiles moved across the "
                                f"cycle {drift} -- a relocation read as a resize reshapes the "
                                "tree (DC-44)")
    chaos.check_sampler(sampler, "relocation-before-plug")
    chaos.check_full(att, back, "relocation-before-plug")


HOPAPP = f"{chaos.BIN}/hopapp"


def hop(x, y, w=640, h=420) -> None:
    """`hopapp` moves its own window there: a frame change with no pointer,
    which is what macOS placing a window looks like to rift (hopapp.m)."""
    with open("/tmp/hopapp.frame", "w") as fh:
        fh.write(f"{x:.0f} {y:.0f} {w:.0f} {h:.0f}\n")
    sh("pkill -USR1 -x hopapp")


def hopper():
    for sid in chaos.all_space_ids(displays()):
        for w in rift("windows", "--space-id", str(sid)) or []:
            if w.get("app_name") == "hopapp":
                return w, sid
    return None


def snapshots_after(home) -> None:
    """Make rift take a fresh space snapshot, as any desktop switch does: away
    to another laptop desktop and back."""
    other = next((s for s in desktops(laptop()) if s != home), None)
    if other is not None:
        show(other)
        show(home)


def watch(ident, sid, seconds) -> dict:
    """The window's live frame against the screen showing desktop `sid`,
    every quarter second: the overhang at the end and the longest spell off
    screen. A frame is right only if it ends right and stays right."""
    worst, since, last = 0.0, None, None
    end = time.time() + seconds
    while time.time() < end:
        d = owner(displays(), sid)
        frame = chaos.live_frames().get(str(ident))
        if d is not None and d.get("space") == sid and frame:
            off = overhang(frame, rect(d["frame"]))
            last = (off, frame, rect(d["frame"]))
            if off > 2:
                since = since or time.time()
                worst = max(worst, time.time() - since)
            else:
                since = None
        time.sleep(0.25)
    return {"overhang": last[0] if last else None, "frame": last[1] if last else None,
            "screen": last[2] if last else None, "off_for": worst}


@scenario("off-edge-floats",
          doc="floats a desktop move or a display change leaves off screen are brought back; one "
              "parked later stays",
          covers=("DC-49", "DC-48"),
          faults=("hop-after-settle",))
def s_off_edge_floats(base):
    """DC-49 and DC-48 (memory off-edge-windows-are-floats). The developer's
    config floats by default, so most windows are ones rift does not lay
    out, and macOS places them itself after a desktop move or a display
    change -- off the far edge, at times. Every float on a desktop that
    changed display is nudged wholly on screen for three seconds after the
    desktop is shown (DC-49); a float a display change leaves almost
    entirely off screen is brought back for ten seconds after it (DC-48); a
    float parked off screen at any other time stays put. The battery never
    asserted any of it, and `scripts/float-desktop-move-test.py` runs only
    by hand.

    The SA's desktop move keeps floats on screen, so `hopapp` plays macOS's
    part. Every check is made and the failures reported together, so one
    rule failing does not hide the other. `hop-after-settle` places the
    float on the moved desktop after its three seconds are up, where rift
    must leave it alone, so the DC-49 rescue assertion has to fail."""
    fault_note("off-edge-floats")
    sh("pkill -x hopapp 2>/dev/null")
    sh(f"nohup {HOPAPP} >/dev/null 2>&1 &")
    made = None
    home = laptop().get("space")
    failed = []
    try:
        found = poll(hopper, 12)
        if not found:
            raise Violation("off-edge-floats: hopapp's window never turned up in rift (setup)")
        w, sid = found
        if not w.get("is_floating"):
            raise Violation(f"off-edge-floats: hopapp's window is not floating ({w}) (setup)")
        ident, idx = str(w["window_server_id"]), w["id"]["idx"]
        lap = laptop()
        home = sid
        sx, sy, sw, sh_ = rect(lap["frame"])
        hop(sx + sw / 2 - 320, sy + sh_ / 3)
        time.sleep(1.5)
        probe = plug_probe(settle_s=2)
        # DC-49: the desktop moves to the probe and macOS places the float
        # 300 px past the probe's far edge, a beat after the move.
        if len(desktops(laptop())) < 2:
            made = make_desktop(laptop())
            show(home)
        pd = by_uuid(displays(), probe["uuid"])
        t_move = observe.mark()
        chaos.sa_move_space_after(home, pd["space"])
        time.sleep(4.5 if "hop-after-settle" in FAULTS else 0.8)
        if home not in desktops(by_uuid(displays(), probe["uuid"])):
            raise Violation(f"off-edge-floats: desktop {home} did not move to the probe (setup)")
        px, py, _, _ = rect(by_uuid(displays(), probe["uuid"])["frame"])
        hop(px - 300, py + 100)
        res = watch(ident, home, 7.0)
        acts = observe.Dump().require().since(t_move)
        moved = [x for x in observe.details(acts, "float_rescued")
                 if isinstance(x, dict) and x.get("window") == idx and x.get("desktop_moved")]
        note(f"after the desktop moved to the probe: {res}; float_rescued {moved[:2]}")
        if res["overhang"] is None or res["overhang"] > 2:
            failed.append(f"a float on a desktop moved to another display was left hanging off "
                          f"it: {res} (DC-49)")
        elif not moved:
            failed.append("observe: no `float_rescued` with `desktop_moved` for the float on the "
                          "moved desktop (DC-49)")
        # And back to the laptop, the float placed off its far edge.
        chaos.sa_move_space_after(home, laptop()["space"])
        time.sleep(0.8)
        lx, ly, lw, _ = rect(laptop()["frame"])
        hop(lx + lw - 340, ly + 100)
        res = watch(ident, home, 7.0)
        note(f"after the desktop came back: {res}")
        if res["overhang"] is None or res["overhang"] > 2:
            failed.append(f"a float on a desktop moved back to the laptop was left hanging off "
                          f"it: {res} (DC-49)")
        if laptop().get("space") != home:
            show(home)
        hop(sx + sw / 2 - 320, sy + sh_ / 3)
        time.sleep(1.5)
        chaos.unplug()
        settle(3)
        # DC-48: the float thrown nearly off screen -- 540 of its 640 px past
        # the laptop's far edge -- while a display is arriving. Seen live on
        # 0.5.10-plus.9: the change's only snapshot came 1.08 s after the
        # reconfiguration, macOS moved the float itself at 1.14 s and this
        # throw landed at 1.20 s, and nothing looked again: the rescue runs
        # at space snapshots, and rechecks on a frame change only on a desktop
        # that changed display.
        before = displays()
        t_plug = observe.mark()
        chaos.write_vdisp_plist(1920, 1080, 1)
        sh(f"launchctl bootstrap gui/{chaos.UID} {chaos.VDISP_PLIST} 2>/dev/null; true")
        time.sleep(0.3)
        hop(sx + sw - 100, sy + 200)
        if not chaos.wait_for_displays(2 + len(chaos.EXTRA_MONITORS)):
            raise Violation("off-edge-floats: the probe never attached (setup)")
        settle(1)
        probe = chaos.probe_display(displays(), before) or probe
        res = watch(ident, home, 6.0)
        acts = observe.Dump().require().since(t_plug)
        rescued = [x for x in observe.details(acts, "float_rescued")
                   if isinstance(x, dict) and x.get("window") == idx]
        note(f"after the plug: {res}; float_rescued {rescued[:2]}")
        if res["overhang"] is None or res["overhang"] > 2:
            failed.append(f"a float the display change left almost off screen was not brought "
                          f"back: {res} (DC-48)")
        # Parked off screen once the change is long over: the user's doing.
        # Snapshots are forced after the park, so the rule is asked and has
        # to say no.
        wait_until(t_plug + 15)
        hop(sx + sw - 100, sy + 200)
        time.sleep(1.0)
        snapshots_after(home)
        res = watch(ident, home, 3.0)
        if res["overhang"] is not None and res["overhang"] <= 2:
            failed.append(f"a float parked off screen after the change had settled was moved "
                          f"back: {res} (DC-48)")
        if failed:
            raise Violation("off-edge-floats: " + "; ".join(failed))
        settled_state(snapshot("floats checked"), "off-edge-floats")
    finally:
        tidy("quit hopapp", lambda: sh("pkill -x hopapp 2>/dev/null"))

        def desktop_home():
            lapd = laptop()
            if lapd is not None and home not in desktops(lapd) and lapd.get("space"):
                chaos.sa_move_space_after(home, lapd["space"])
                settle(2)
            if laptop().get("space") != home:
                show(home)
        tidy("bring the desktop back to the laptop", desktop_home)

        def unmake():
            if made is not None and made in chaos.all_space_ids(displays()) \
                    and not rift("windows", "--space-id", str(made)):
                destroy_desktop(made)
                show(home)
        tidy("destroy the desktop made to keep behind", unmake)
