"""SA-12: desktops moved through the addition, checked against the window server
and against Dock's own order. Adapted from `scripts/desktop-move-test.py` and
`scripts/desktop-move-seam-test.py`, which stay where they are.

The window server's order is what `CGSCopyManagedDisplaySpaces` lists. Dock
keeps a model of its own, and on macOS 27.2 it no longer moves desktops
itself: the addition moves them with a SkyLight transaction and then has Dock
re-read the layout (`refreshSpacesIfNeeded`). Were that re-read missing,
nothing would look wrong until Dock acted on its stale copy -- so besides the
window server's order, this steps through desktops with ⌃→, which walks
Dock's own order, and focuses each moved desktop through the addition, which
finds it only in Dock's model of the display it now belongs to.

What changed from the originals, and why:

- rift keeps running. The originals stopped it so its display record could
  not put a reordered display back; that record acts on display churn, and
  nothing here plugs or unplugs anything, so a reorder rift undid on its own
  would itself be a finding. The harness measures the build and the addition
  together, which is the point of running it across the merge.
- No display is plugged or unplugged. The guest keeps its probe display
  attached for everyone (docs/vm-harness.md), so "the other display" is that
  one, and the seam half moves a desktop onto it instead of plugging a probe.
- The desktop that moves is one the harness makes for itself with the
  addition's SPACE_CREATE and destroys at the end, and the seam windows are
  two `laggyapp` processes of its own, so nothing another harness left on a
  desktop is ever moved.
"""
import os
import subprocess
import time

import sa_ws as ws
from sa_guest import (WORK, cli, create_space, desktops_on, destroy_space, main_uuid, occupy, park_pointer, query,
                      say, spaces_on, wait_for)

STEP_S = 1.5
CTRL_STEP_S = 1.2


def ids_on(uuid):
    return spaces_on(uuid)


def focus(space):
    verdict, _ = ws.sa_focus(space)
    time.sleep(1.0)
    return verdict in (1, "none")


def move(space, after, show=False):
    ws.sa_move(space, after, show)
    time.sleep(STEP_S)


def ctrl_right():
    ws.run([ws.DTOOL, "key", "124", "ctrl"], timeout=10)
    time.sleep(CTRL_STEP_S)


def walk_order(uuid, ids):
    """Step from the first desktop through the rest with ⌃→ and report what
    Dock visited. The pointer sits on the display being walked, so the
    shortcut acts on it."""
    if not focus(ids[0]) or ws.current_space(uuid) != ids[0]:
        return None
    d = next((x for x in ws.displays() if x["uuid"] == uuid), None)
    if d:
        x, y, w, h = d["bounds"]
        ws.post_pointer(x + w / 2, y + h / 2)
        time.sleep(0.2)
    seen = [ids[0]]
    for _ in ids[1:]:
        ctrl_right()
        seen.append(ws.current_space(uuid))
    return seen


def run_phase(ctx):
    dm = {"checks": [], "dock_walk": None}
    ctx.result["desktop_move"] = dm

    def check(ok, name, detail=""):
        dm["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        say("%s %s %s" % ("ok  " if ok else "FAIL", name, detail))
        return ok

    main = main_uuid()
    others = [d for d in ws.layout() if d["uuid"] != main]
    if not others:
        dm["error"] = "needs a second display; the guest's probe display is not attached"
        return
    ext = others[0]["uuid"]
    pid = ws.dock_pid()
    shown_main, shown_ext = ws.current_space(main), ws.current_space(ext)
    # The probe display's own desktop is about to be hidden behind a moved
    # one; keep rift's litter retirement off it (see sa_guest.occupy).
    occ = occupy(ctx, ext)
    protected = bool(occ and occ.get("ok"))
    dm["probe_desktop_protected"] = protected
    own = desktops_on(main)
    if not own:
        dm["error"] = "no desktop on the main display"
        return
    temp = create_space(ctx, own[-1])
    if temp is None:
        dm["error"] = "SPACE_CREATE made no desktop to move"
        return
    try:
        ids = ids_on(main)
        dm["created"] = {"after": own[-1], "position": ids.index(temp), "of": len(ids)}
        check(ids[-1] == temp, "SPACE_CREATE puts the new desktop last on its display", "order %s" % ids)
        if ids[-1] != temp:
            # Everything below moves `temp` relative to its neighbours; put
            # it last so the expected orders are simple to state.
            move(temp, ids[-1])
            ids = ids_on(main)

        walked = walk_order(main, ids)
        dm["dock_walk_seen"] = walked
        dock_walk = walked == ids
        dm["dock_walk"] = "available" if dock_walk else "unavailable"
        if not dock_walk:
            dm["dock_walk_why"] = "⌃→ walked %s, not %s, before anything moved" % (walked, ids)

        say("-- reorder within a display")
        first = ids[0]
        want = [first, temp] + ids[1:-1]
        move(temp, first)
        check(ids_on(main) == want, "window server order after moving a desktop behind the first",
              "%s, want %s" % (ids_on(main), want))
        if dock_walk:
            walked = walk_order(main, want)
            check(walked == want, "Dock's ⌃→ order after moving a desktop behind the first",
                  "%s, want %s" % (walked, want))
        move(temp, ids[-2])
        check(ids_on(main) == ids, "window server order after moving it back", "%s, want %s" % (ids_on(main), ids))
        if dock_walk:
            walked = walk_order(main, ids)
            check(walked == ids, "Dock's ⌃→ order after moving it back", "%s, want %s" % (walked, ids))
        focus(shown_main)

        say("-- move to the other display and back")
        anchor = ids_on(ext)[-1]
        move(temp, anchor)
        check(ws.display_of(temp) == ext, "the window server puts a moved desktop on the other display",
              "%s" % ws.shape())
        check(temp not in ids_on(main), "the moved desktop is gone from its own display", "%s" % ids_on(main))
        check(focus(temp) and ws.current_space(ext) == temp, "Dock finds the moved desktop on the other display and shows it",
              "shows %s" % ws.current_space(ext))
        focus(shown_ext)
        move(temp, ids[-2])
        check(ids_on(main) == ids, "a desktop moved back lands in its old place", "%s, want %s" % (ids_on(main), ids))
        check(focus(temp) and ws.current_space(main) == temp, "Dock finds it back on its own display",
              "shows %s" % ws.current_space(main))
        focus(shown_main)

        say("-- move with focus (rift's create-and-place)")
        if not protected:
            # Showing a moved desktop on the probe display hides its own; with
            # no window parked there, rift may retire it as litter mid-check.
            dm["skipped"] = ["a desktop moved with focus is on the other display and shown there: "
                             "the probe display's own desktop could not be protected from rift's litter retirement"]
            dm["seam"] = {"error": "the seam check moves a desktop onto the probe display with focus too"}
            check(ws.dock_pid() == pid, "Dock never restarted", "was %s, now %s" % (pid, ws.dock_pid()))
            return
        move(temp, anchor, show=True)
        check(ws.display_of(temp) == ext and ws.current_space(ext) == temp,
              "a desktop moved with focus is on the other display and shown there",
              "%s shows %s" % (ws.display_of(temp), ws.current_space(ext)))
        check(ws.current_space(main) in ids_on(main), "its old display still shows one of its own desktops",
              "shows %s" % ws.current_space(main))
        move(temp, ids[-2])
        check(ids_on(main) == ids, "back in place after a move with focus", "%s, want %s" % (ids_on(main), ids))
        focus(shown_ext)
        focus(shown_main)

        seam(ctx, dm, temp, main, ext, ids)
        check(ws.dock_pid() == pid, "Dock never restarted", "was %s, now %s" % (pid, ws.dock_pid()))
    finally:
        if ws.current_space(ext) != shown_ext and shown_ext in ids_on(ext):
            focus(shown_ext)
        if ws.current_space(main) != shown_main and shown_main in ids_on(main):
            focus(shown_main)
        if temp in ws.order():
            destroy_space(temp, ctx)


def visible_fraction(frame, display):
    x, y, w, h = frame
    dx, dy, dw, dh = display
    ox = max(0, min(x + w, dx + dw) - max(x, dx))
    oy = max(0, min(y + h, dy + dh) - max(y, dy))
    return (ox * oy) / float(w * h) if w and h else 0.0


def seam(ctx, dm, temp, main, ext, ids):
    """The seam report from real use: move a desktop onto the other display
    and some windows end up over the seam with a sliver left to grab. Tiled
    windows are laid out by the tree for the new screen; floating ones are
    not laid out at all, and a position remembered in the old display's
    coordinates would land exactly there. One of each, on the harness's own
    desktop, read back from the window server after the move."""
    s = {}
    dm["seam"] = s
    say("-- seam: windows on a desktop moved to the other display")
    if not focus(temp) or ws.current_space(main) != temp:
        s["error"] = "could not show the harness's desktop on the main display"
        return
    d = next(x for x in ws.displays() if x["uuid"] == main)
    x, y, w, h = d["bounds"]
    ws.post_pointer(x + w / 2, y + h / 2)
    windows = []
    for args in (["0", "997"], ["0", "998"]):
        proc = subprocess.Popen([ws.LAGGYAPP] + args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        ctx.children.append(proc)
        ctx.save_state()
        title = "laggy %sms/%sms" % tuple(args)
        win = wait_for(lambda: next((w for w in ws.window_list(owner="laggyapp") if w["name"] == title
                                     and w["layer"] == 0), None), 10.0, 0.25)
        if not win:
            s["error"] = "laggyapp did not open %r" % title
            return
        windows.append({"title": title, "number": win["number"], "pid": proc.pid})
    time.sleep(1.5)

    def rift_record(number):
        for sid in ws.order():
            for rw in query("windows", "--space-id", sid) or []:
                if rw.get("window_server_id") == number:
                    rw["_space"] = sid
                    return rw
        return None

    for win in windows:
        rw = wait_for(lambda: rift_record(win["number"]), 8.0, 0.5)
        if not rw:
            s["error"] = "rift does not know %s" % win["title"]
            return
        win["rift_id"] = rw.get("id")
        if rw["_space"] != temp:
            # Opened on another desktop: send it to the harness's own.
            cli("execute", "window", "focus", "--window-id", json_id(rw), "--window-server-id", win["number"])
            time.sleep(0.6)
            cli("execute", "space", "move-window", ws.global_index(temp))
            time.sleep(1.0)
    # The guest's config floats every window (its catch-all rule); tile the
    # first, leave the second floating.
    first = rift_record(windows[0]["number"])
    cli("execute", "window", "focus", "--window-id", json_id(first), "--window-server-id", windows[0]["number"])
    time.sleep(0.6)
    cli("execute", "window", "toggle-float")
    time.sleep(1.2)
    for win in windows:
        rw = rift_record(win["number"]) or {}
        win["space_before"] = rw.get("_space")
        win["kind"] = "tiled" if rw.get("is_tiled", not rw.get("is_floating")) else (
            "float" if rw.get("is_floating") else "limbo")
    s["kinds"] = [w["kind"] for w in windows]
    anchor = ids_on(ext)[-1]
    move(temp, anchor, show=True)
    time.sleep(3.0)
    ext_bounds = next(x for x in ws.displays() if x["uuid"] == ext)["bounds"]
    frames = {w["number"]: w["bounds"] for w in ws.window_list(owner="laggyapp")}
    shown = ws.current_space(ext) == temp
    report = []
    for win in windows:
        frame = frames.get(win["number"])
        frac = visible_fraction(frame, ext_bounds) if frame else 0.0
        report.append({"kind": win["kind"], "frame": frame, "visible": round(frac, 3)})
    s["windows"] = report
    s["shown_on_other_display"] = shown
    s["ok"] = shown and all(r["visible"] > 0.9 for r in report)
    say("seam: %s" % report)
    move(temp, ids[-2])
    for win in windows:
        try:
            os.kill(win["pid"], 15)
        except OSError:
            pass
    time.sleep(1.0)


def json_id(rw):
    import json
    wid = rw.get("id") or {}
    return json.dumps({"pid": wid.get("pid"), "idx": wid.get("idx")})
