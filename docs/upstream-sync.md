# Syncing with upstream

Written 2026-09-21, against upstream `c345d6a7` (v0.5.10) and fork
`5c97bbe1`. Measurements go stale; the reasoning should not.

## Where the fork sits

```
$ git fetch upstream --tags
$ git rev-list --left-right --count upstream/main...main
61  160
```

Sixty-one upstream commits the fork does not have, a hundred and sixty of its
own. None of the sixty-one carry a `(cherry picked from commit …)` trailer in
this fork's history, so none of them have been taken in.

**Upstream at that commit compiles cleanly.** The note that it does not was
about `v0.5.8`, which is long past.

## Merge, not cherry-pick

The fork's earlier practice was to take upstream in commit by commit, because
the CI format gate would otherwise hand nightly rustfmt every file upstream
touched — the wholesale reformatting [AGENTS.md](../AGENTS.md) exists to
prevent. That reason is gone: the gate in
[`.github/workflows/test.yml`](../.github/workflows/test.yml) now skips merges
(`--no-merges`) and subtracts anything upstream already carries (`--not
--remotes=upstream`), which is exactly the sync-merge case.

And cherry-picks never move the number. A fork that picks upstream's work one
commit at a time stays sixty-one behind for ever, because the commits it has
taken are not the commits upstream has. Only a merge makes `git rev-list` say
zero.

So: merge, and decline the upstream commits this fork does not want by taking
our side inside the resolution rather than by leaving them out of the range.
Write the declines down under "Declined from upstream" in
[CHANGELOG.md](../CHANGELOG.md).

## What it costs

```
$ git merge --no-commit --no-ff upstream/main
25 conflicted files, 53 conflict hunks, 72 files auto-merged
```

Most of it is small. The hunks concentrate where you would expect:

| file | hunks |
| --- | --- |
| `src/actor/reactor.rs` | 12 |
| `src/layout_engine/engine.rs` | 9 |
| `.github/workflows/release.yml` | 4 |
| `src/bin/rift-cli.rs`, `src/actor/reactor/events/outcome.rs` | 3 each |
| eleven more files | 1–2 each |

One thing in the merge is not a conflict at all and is the single largest piece
of work. `2ec98815 perf: combine event taps` **deletes**
`src/actor/event_tap.rs` and `src/actor/gesture_tap.rs`, folding both into a
new `src/actor/input.rs`; git reports them as `UD` (modified by us, deleted by
them). The fork has 428 lines of its own in those two files — edge-drag resize,
the tile-frame hit test, the 8 ms modifier-drag interval.

The saving grace, worth checking again before starting: **upstream made no
logic change to either file before moving them.**

```
$ git diff --stat $(git merge-base main upstream/main) 2ec98815~1 \
    -- src/actor/event_tap.rs src/actor/gesture_tap.rs
(empty)
```

So `input.rs` is a pure reorganisation of the versions the fork branched from,
and the fork's 428 lines re-apply into the corresponding regions rather than
needing a rewrite.

## Reading the sixty-one

Twenty-two `fix`, seventeen `chore`, nine `perf`, nine `feat`, one `ci`, one
revert. Seven have a commit body; the rest are a subject line, and some of
those are `chore: lol`, `chore: brandng` and `fix: avoid redundant layout
[asses`. Read the diffs, not the subjects.

A useful way to order the work is by how far this fork has already moved the
files each upstream commit touches — the risk is not the size of the upstream
change, it is how much of the fork's own work sits in the same place.

**Take, cheaply.** These cherry-pick clean against `main` today, which is a
good proxy for "merges without argument":

- `be3bbeaa fix: memory leaks in ipc`
- `9b4f133f fix(traditional): avoid panic when join collapses the shared parent (#470)`
- `1714f90a fix: windowtitlechanged not firing (#471)` — two lines
- `c33cf4a7 fix: add missing outcome`
- `e9eafba7 fix: pause mouse focus while menu open`
- `dd9ad8f4 perf: menu bar`

**Take, carefully — high value, lands in the fork's most-rewritten code.**

- `05fbe10d fix: release the display-churn gate on an edge, not on every
  snapshot (#503)` is thirty-four lines with the best commit message in the
  range, and it is a bug this fork still has: `releases_display_churn_refresh_quarantine`
  is set on every coherent snapshot and read as a level, so a screenshot
  overlay or a browser dropdown triggers a full inventory refresh and a raise.
  Upstream measured 320 refreshes and 241 raises from one screenshot overlay.
  Its own churn work makes this fork *more* exposed to that, not less.
- `d3be1bc1 perf: bulk window attributes (2-4x faster)` — real, and it touches
  AX paths the fork has opinions about.
- `2ec98815 perf: combine event taps` — see above.
- `52b2846b feat: move-workspace-to-display (#314)`, `1628c1c2 feat: floating
  layout`, `44d7fa11 feat: more display/space scoping` — features, additive,
  but they land in `layout_engine` where the fork has diverged most.

**Look hard before taking.**

- `83f3b666 feat: experimentally ignore axuielementdestroyed` puts the whole
  `AXUIElementDestroyed` handler behind a feature flag that returns early. The
  fork has a more careful fix for the same class of problem in the same place —
  `remove_stale_windows` for apps that never fire window-closed, and
  `is_current_window_element` so a late destroy for a superseded element cannot
  tear down its replacement. Keep the fork's body; the flag is not worth the
  branch.
- `c8d3afa3 chore: lol` strips the comments crediting OmniWM for two pieces of
  reasoning this codebase borrowed. Attribution is cheap to keep.
- `7a59369b` reverts `6baa565a`; take both or neither.

## Standing decision: keep the fork's display restoration

Decided 2026-11-22, with upstream at v0.8.6 (262 commits past the v0.5.10
sync; a trial merge gives 85 conflicted files and 388 hunks, and upstream
needs Rust 1.100 to build). Revisit it at every sync, but the default is set.

**Keep `display_record`, `display_archive`, `restore_display_layouts` and the
arrival/departure pass. Do not replace them with upstream's display handling.**

Upstream's model since v0.7 is shared ("global") workspaces: one numbered set
for the whole machine, each workspace pinned to a display by UUID and to a home
desktop by space id, redistributed by `balance_display_workspaces` whenever the
display set changes. That is a cleaner anchor than per-desktop sets and worth
moving toward. But it has no record of what a departing display took with it
and no act of bringing it back. If the display returns on the same space id,
the home-space pin re-attaches its workspaces; if macOS mints a new desktop,
which it does for the LG every time and which macOS 27 makes routine by
reaping desktops, the workspaces are simply rebalanced like any others.

Upstream knows. Issue 633 ("Windows stay on built-in display after external
monitor wakes from standby", v0.7.2, reproducible every time, new space id on
every return) was closed *not planned* on 2026-11-08 with "switch to shared
mode" as the answer, and the reporter never confirmed it helped. PR 634, a
contributor's record-and-return fix that reads like a sketch of this fork's
design, was closed unmerged on 2026-11-17. Sleep-related reports 588 and 589
were closed completed without a confirmation in the thread.

So at a merge: take upstream's UUID pinning, display rules and churn
quarantine where they merge cleanly, and port the fork's record-and-return
machinery onto them. Pin `virtual_workspaces.mode = "per_display"` unless the
record logic has been checked under shared mode, since both want to own where
a desktop's tree lives after an unplug. Drop this decision only if upstream
lands a fix that survives a display returning on a new desktop; the test is
the lock-screen standby cycle in issue 633, run in the VM battery.

## Standing decision: take upstream's slot preservation

Decided 2026-11-22, same day as the display decision above, and it goes the
other way: **the fork adopts upstream's design for keeping a window's layout
slot across minimize, Cmd+H hide and native fullscreen**, replacing
`src/actor/reactor/fullscreen_slots.rs` and the minimize slot restore in
`events/window.rs`.

Upstream's `0677b05 feat: preserve window position across hides/minimizes/
fullscreens (#647)` keeps the window's leaf in the tree and marks it
non-participating (`window_participates` / `set_window_participation` on every
layout system; bsp keeps an `inactive` set). The geometry pass skips leaves
with no participating window, and splits whose children were all skipped, so
the sibling takes the whole area and no empty tile is drawn. On return the bit
flips and the window is back in its exact slot with its old ratios. One source
of truth, the tree.

The fork's approach removes the node, keeps a side snapshot, and re-matches it
against a tree that may have moved, with a fallback that can drop the window
into a neighbouring stack. Cmd+H has no slot restore at all, so hidden windows
re-enter at the insertion point. Two sources that can drift is the class of
bug behind this autumn's ghost tiles and limbo windows.

It is a port of the idea, not of the diff: the commit is 20 files and 1,592
insertions on upstream's reworked layout engine and will not cherry-pick onto
v0.5.10. When porting, every fork feature that walks the tree must skip
non-participating leaves or it will target invisible windows: tile halo,
directional focus, drop targets, display archive and restore, and the ghost
rule in `update_layout`. This changes what happens once rift has decided a
window is gone for now; it does not decide that, so the ghost-tile tracking
question stays open on its own.

## The workflows come too

Easy to miss, because they are not conflicts and they do not fail until the
merge is *pushed*: upstream ships GitHub Actions workflows, and a sync adds
them to this fork, pointed at upstream's infrastructure and firing on this
fork's pushes.

The v0.5.10 sync brought two. `docs.yml` dispatches a docs rebuild at
`acsandmann/rift-docs` and fails on every qualifying push with "Resource not
accessible by personal access token" — declined. `tag.yml` tags any push to
`main` that changes `Cargo.toml`, so the sync's own version bump auto-created
and pushed `v0.5.10-plus.1`, which nobody asked for; the tag was deleted.

So: after resolving, before pushing, diff `.github/workflows/` and decide on
each new file deliberately. `git diff --name-status <base> HEAD -- .github/`.

## Order of operations

1. `git fetch upstream --tags`, then merge in a throwaway detached worktree
   (`git worktree add --detach …`) — Eric often has another session in the main
   checkout, and a half-merged `main` there is the worst outcome.
2. Resolve. Take our side wherever the fork has deliberately diverged, and
   note the declines for the changelog as you go.
3. Port the fork's `event_tap.rs`/`gesture_tap.rs` work into `input.rs`.
4. `just check`, then the VM battery and the hands-on pointer pass in
   [vm-harness.md](vm-harness.md) — the merge touches the churn, layout and
   input paths those exist for, and `cargo test` will not see a regression
   there.
5. Version: upstream is `0.5.10`, so the fork becomes `0.5.10-plus.1`. CI
   refuses to release when the tag, `Cargo.toml`, `Cargo.lock` and
   `CHANGELOG.md` disagree.
6. Only then move `main` onto the result.

Expect imported upstream *tests* to assert upstream behaviour this fork
diverges from. The code change is usually still right: retarget the test rather
than dropping it, and confirm the retargeted test fails against a revert of the
fix.
