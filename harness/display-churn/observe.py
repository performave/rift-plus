"""
What rift decided during a scenario, read back from its flight recorder.

The battery's invariants (`chaos.check_full`) judge the state a churn leaves
behind. Two builds can leave the same state for different reasons -- the
display record putting everything back, or macOS happening not to move
anything -- and only the first survives a churn the second does not happen
to match. The record's decisions are written to the always-on flight
recorder as `Act` lines (`record_members`, `reconcile`, `pass_done`, ...;
docs/tracing.md, docs/display-churn.md), so this reads them: once per
checkpoint, sliced by time, never by line index, because the recorder is a
ring and a churn can wrap it.

Guest only, Python 3.9, standard library. Used by scenarios.py for the
assertions each new scenario makes, and by run.py for the summary it prints
for every scenario of the battery, old and new.
"""
import json
import os
import time

import chaos

DUMP = "/tmp/dc-observe.trace"

# The display record's own vocabulary, and the acts around it that the DC
# entries of docs/regression-catalogue.md name in their Observe lines. Counted
# for every scenario so a parity run can say which of them went missing.
VOCABULARY = (
    "display_reconfig", "display_churn_end",
    "pre_churn", "pre_churn_pinned",
    "record", "record_members", "settle", "reconcile", "pass_done",
    "record_arrival", "record_forget", "record_give_up", "record_revived",
    "record_aftercare", "record_edit", "record_kept_off_unknown",
    "record_refresh_survivor", "archive_adopt",
    "litter_noted", "litter_destroyed",
    "layout_stale_cache", "layout_resend_unanswered",
    "resize_ignored_relocation", "resize_ignored_after_display_change",
    "float_rescued", "fullscreen_slot", "hidden_tile_untiled",
)

# The acts only `displaced_windows = "spaces"` produces: the departure record,
# its return, the arrival record and the revival. Seen in `float` or `tile`
# they mean the mode switch did not take, and the cell measured `spaces` a
# second time.
SPACES_ONLY = ("record", "record_members", "settle", "reconcile", "record_arrival",
               "record_revived", "record_give_up")

# The decisions whose order is the story of a churn, kept in sequence.
SEQUENCE = (
    "record_arrival", "record_members", "record", "settle", "reconcile", "pass_done",
    "record_forget", "record_give_up", "record_revived", "record_edit",
    "record_refresh_survivor", "record_aftercare", "record_kept_off_unknown",
    "litter_destroyed",
)


class Unreadable(chaos.Violation):
    """The flight recorder could not be dumped or read. A Violation, so a
    scenario that cannot see what rift decided fails rather than passing on
    a silence it never heard."""


class Dump:
    """One flight-recorder dump: its Act lines (and Out lines, on request),
    with the dump's own clock tied to this process's wall clock."""

    def __init__(self, path: str = DUMP, outs: bool = False, spaces: bool = False):
        # The wall clock read before asking, as `chaos.churn_intervals_wall`
        # does: rift stamps `dumped_at_ms` as it starts writing, so a reading
        # taken after the reply is late by the write.
        self.requested = time.time()
        try:
            os.remove(path)
        except OSError:
            pass
        chaos.sh(f"{chaos.CLI} execute trace dump {path}", timeout=60)
        self.dumped_at = None
        self.acts = []
        self.outs = []
        # (ms, {display uuid: [desktops]}, {display uuid: shown desktop}) for
        # every SpaceStateChanged the reactor handled: what macOS had given
        # each display at each report, which the queries cannot answer after
        # the fact.
        self.reports = []
        try:
            with open(path) as fh:
                head = fh.readline()
                if head.startswith("Flight "):
                    self.dumped_at = json.loads(head[7:]).get("dumped_at_ms")
                for line in fh:
                    if line.startswith("Act "):
                        try:
                            e = json.loads(line[4:])
                        except ValueError:
                            continue
                        self.acts.append((e.get("ms") or 0, e.get("kind"), e.get("detail")))
                    elif outs and line.startswith("Out "):
                        try:
                            e = json.loads(line[4:])
                        except ValueError:
                            continue
                        self.outs.append((e.get("ms") or 0, e.get("idx"), e.get("frame")))
                    elif spaces and line.startswith("Ev ") and '"SpaceStateChanged"' in line:
                        ms, _, body = line[3:].partition(" ")
                        try:
                            state = json.loads(body)["SpaceStateChanged"]
                            shown = {sc.get("display_uuid"): sc.get("space")
                                     for sc in state.get("screens") or []}
                            self.reports.append((int(ms), state.get("display_space_ids") or {},
                                                 shown))
                        except (ValueError, KeyError, TypeError):
                            continue
        except OSError:
            pass
        self.ok = self.dumped_at is not None

    def require(self) -> "Dump":
        if not self.ok:
            raise Unreadable("the flight recorder could not be dumped "
                             "(is rift answering? `execute trace dump` wrote nothing)")
        return self

    def ms_of(self, wall: float) -> float:
        """The recorder's clock at a wall-clock moment of this process. A
        moment before rift last started maps below zero, which takes in
        everything the new process recorded."""
        return self.dumped_at - (self.requested - wall) * 1000.0

    def wall_of(self, ms: float) -> float:
        return self.requested - (self.dumped_at - ms) / 1000.0

    def since(self, wall: float, kinds=None, until: float = None) -> list:
        """Acts at or after `wall` (and before `until`), oldest first."""
        lo = self.ms_of(wall)
        hi = self.ms_of(until) if until is not None else None
        return [a for a in self.acts
                if a[0] >= lo and (hi is None or a[0] < hi)
                and (kinds is None or a[1] in kinds)]

    def outs_since(self, wall: float) -> list:
        lo = self.ms_of(wall)
        return [o for o in self.outs if o[0] >= lo]

    def since_reports(self, wall: float) -> list:
        lo = self.ms_of(wall)
        return [r for r in self.reports if r[0] >= lo]

    def first_listing(self, wall: float, uuid: str):
        """The desktops the first report after `wall` that names display
        `uuid` gave it, and the one it showed: what macOS handed a display
        as it arrived, before anything rift did about it."""
        lo = self.ms_of(wall)
        for ms, listing, shown in self.reports:
            if ms >= lo and uuid in listing:
                return list(listing.get(uuid) or []), shown.get(uuid)
        return None, None


def mark() -> float:
    """A point on the wall clock to slice later dumps from."""
    return time.time()


def details(acts: list, kind: str) -> list:
    return [d for _, k, d in acts if k == kind]


def stage(detail) -> str:
    """`pass_done`'s stage, "Away" or "Back"."""
    if isinstance(detail, list) and detail:
        return str(detail[0])
    return "?"


def label(kind: str, detail) -> str:
    """An act as it appears in a sequence: `pass_done:Back`,
    `record_arrival:skipped` and so on, so a sequence says which way each
    decision went and not only that it was made."""
    if kind == "pass_done":
        return f"pass_done:{stage(detail)}"
    if kind == "record_arrival" and isinstance(detail, dict):
        if "skipped" in detail:
            return "record_arrival:skipped"
        if detail.get("superseded_by_departure"):
            return "record_arrival:superseded"
    return kind


def churns(acts: list) -> list:
    """Each display change as (start ms, end ms or None): from the first
    `display_reconfig` carrying a churn flag to the `display_churn_end` that
    closed it. Only the end that matched its epoch closed one (detail
    `[expected, epoch, active]`), as `chaos.churn_intervals_wall` reads it."""
    spans, opened = [], None
    for ms, kind, detail in acts:
        if kind == "display_reconfig":
            try:
                flags = int(detail[1])
            except (TypeError, ValueError, IndexError):
                continue
            if opened is None and flags & chaos.CHURN_FLAGS:
                opened = ms
        elif kind == "display_churn_end":
            if (isinstance(detail, list) and len(detail) == 3
                    and detail[0] == detail[1] and detail[2]):
                spans.append((opened if opened is not None else ms, ms))
                opened = None
    if opened is not None:
        spans.append((opened, None))
    return spans


def latencies(acts: list) -> dict:
    """How long each of the record's decisions took after the display change
    it answered, in ms. These are what a parity run calls convergence: the
    reactor rewrite and upstream's churn quarantine both move them, and a
    return that starts waiting for its deadline (three seconds) instead of
    for the windows shows up here first."""
    spans = churns(acts)
    out = {"churn_ms": [round(b - a) for a, b in spans if b is not None]}

    def owner(ms):
        best = None
        for a, _ in spans:
            if a <= ms:
                best = a
        return best

    wanted = {
        "record": "record_ms", "settle": "settle_ms", "record_arrival": "arrival_ms",
        "reconcile": "reconcile_ms",
    }
    for ms, kind, detail in acts:
        key = wanted.get(kind)
        if kind == "pass_done":
            key = "back_ms" if stage(detail) == "Back" else "away_ms"
        if key is None:
            continue
        start = owner(ms)
        if start is None:
            continue
        out.setdefault(key, []).append(round(ms - start))
    return out


def writes_mid_churn(outs: list, acts: list) -> int:
    """Frames rift wrote while a display change was under way. docs say
    never, for a window macOS is relocating; the battery's dumps show some
    in every churn, so this is a number to compare, not an invariant."""
    spans = [(a, b) for a, b in churns(acts) if b is not None]
    return sum(1 for ms, _, _ in outs if any(a <= ms <= b for a, b in spans))


def summarise(dump: Dump, wall: float) -> dict:
    """Everything a parity run compares about one scenario. With no dump --
    rift not answering -- there is nothing to compare, which is not the same
    as every act having gone missing, so the counts are left out."""
    if not dump.ok:
        return {"dump": False, "acts": None, "seq": None, "lat": {}, "mid_churn_writes": None}
    acts = dump.since(wall)
    counts = {}
    for _, kind, _ in acts:
        if kind in VOCABULARY:
            counts[kind] = counts.get(kind, 0) + 1
    seq = [label(k, d) for _, k, d in acts if k in SEQUENCE]
    return {
        "dump": dump.ok,
        "acts": counts,
        "seq": seq[:80],
        "lat": latencies(acts),
        "mid_churn_writes": writes_mid_churn(dump.outs_since(wall), acts) if dump.outs else None,
    }
