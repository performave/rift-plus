# Syncing with upstream

The playbook for taking upstream rift's work into this fork. Rewritten
2026-11-22, after the v0.8.6 merge (`aa2fbb1f`), for whoever runs the next
sync. Measurements go stale; the reasoning should not.

The v0.8.6 sync has its own record, and the next one should start by reading
it: [upstream-sync-plan.md](upstream-sync-plan.md) is the work order (every
conflicted file, every port, every gate) and
[upstream-sync-log.md](upstream-sync-log.md) is what happened, including every
place the plan was wrong.

## Where the fork sits

```
$ git fetch upstream --tags
$ git rev-list --left-right --count upstream/main...main
```

The left number is what upstream has that the fork does not; only a merge
brings it to zero. After the v0.8.6 merge it was `0 426`.

| sync | upstream | taken in | conflicts | record |
| --- | --- | --- | --- | --- |
| v0.5.10, 2026-09-25 | `c345d6a7` | 61 commits | 25 files, 53 hunks | `[0.5.10-plus.1]` in [CHANGELOG.md](../CHANGELOG.md) |
| v0.8.6, 2026-11-22 | `f13c2513` | 262 commits | 85 files, 392 hunks | the plan and the log above, `[0.8.6-plus.1]` in the changelog |

## Merge, not cherry-pick

The fork once took upstream in commit by commit, because the CI format gate
would otherwise hand nightly rustfmt every file upstream touched: the wholesale
reformatting [AGENTS.md](../AGENTS.md) exists to prevent. That reason is gone.
The gate in [`.github/workflows/test.yml`](../.github/workflows/test.yml) skips
merges (`--no-merges`) and subtracts anything upstream already carries (`--not
--remotes=upstream`), which is exactly the sync-merge case; see
[the format gate across a merge](#the-format-gate-across-a-merge).

And cherry-picks never move the number. A fork that picks upstream's work one
commit at a time stays behind for ever, because the commits it has taken are
not the commits upstream has.

So: merge, and decline the upstream commits this fork does not want by taking
our side inside the resolution rather than by leaving them out of the range.
Write each decline down under "Declined from upstream" in
[CHANGELOG.md](../CHANGELOG.md), in the same commit.

## Sizing the next one

Do a trial merge before planning anything, in a throwaway detached worktree:

```
$ git worktree add --detach ../rift-trial main
$ git -C ../rift-trial merge --no-commit --no-ff upstream/main
```

Then look past the conflict count, which misleads in both directions:

- **It overstates.** Fifteen of v0.8.6's conflicted files held no fork
  behaviour at all, only the rustfmt reflow of an earlier sync. Compare the
  fork's side with the base, whitespace, commas and braces stripped, before
  pricing a file as a port.
- **It understates where upstream replaced a file rather than editing it.**
  At v0.5.10 that was `event_tap.rs` and `gesture_tap.rs` folded into
  `input.rs`. At v0.8.6 it was the layout engine (PR 688), the reactor's
  event outcome and window admission (#700, #702), the spaces actor, and
  `drag_swap.rs` into `drag.rs`. Look for `UD` and `DU` files, and for files
  upstream rewrote that the fork has built on.
- **Price the fork's tests**, with `harness/test-ledger/ledger.py
  --simulate-merge theirs`. It merges with `-X theirs`, which keeps the fork's
  non-conflicting hunks, so it undercounts what a whole-file `checkout
  --theirs` loses: 296 tests at v0.8.6, where it predicted 262.
- **The toolchain.** v0.8.6 needed Rust 1.100, for one call in the `cgs`
  crate. `cargo +<version> check` on upstream's tip says so before the merge
  does.
- **New dependencies**: read each one's licence and build script once. `cgs`,
  which v0.8.6 brought in for the Settings window, the overview and the stack
  line, is GPL-3.0 and is linked into every release since 0.8.6-plus.1.
- **New workflows**: see [The workflows come too](#the-workflows-come-too).

## How the v0.8.6 sync was run

Worth repeating, because it held up:

1. **Baselines first.** build-release, config-compat, test-ledger and
   trace-golden are recorded on the pre-merge build; every VM harness records
   its baseline in the same sitting as its check
   ([harness/README.md](../harness/README.md)).
2. **A plan with one resolution per conflicted file**: take theirs; take
   theirs and port the fork's behaviour back; keep ours and apply upstream's
   hunks by hand; or re-home the fork's logic out of a file upstream deleted.
   Each file's entry says why.
3. **A merge commit that compiles**, and does nothing else. Fork code that
   does not build on the new tree yet goes behind a temporary cargo feature
   (`pending-port`, off). The test ledger reports its tests as cfg'd out, so
   their count is the progress meter, and nothing is lost quietly. The version
   goes to `<upstream>-plus.1` in the same commit, with a changelog section of
   its own ([releasing.md](releasing.md#a-version-waiting-to-be-tagged)):
   build-release refuses a version that names an older upstream than HEAD
   contains, and refuses an untagged version without a section.
4. **One port per fork subsystem**, a Conventional Commit each, in dependency
   order, each removing its own gates, each with a harness as its gate.
5. **rerere on** in the integration worktree, so redoing the merge onto a
   later upstream, or onto a newer `main`, replays the resolutions.
6. **Never `git rebase` across the merge commit.** A plain rebase drops the
   merge and replays upstream's commits one at a time onto the new base,
   throwing the resolution away. Move port commits with `git rebase --onto
   <merge> <old-base>`, and take a newer `main` in by redoing the merge.

## What the last two syncs taught

- **Resolve an interleaved file whole.** Where git paired unrelated
  functions (`reactor.rs`, `engine.rs`, `bsp.rs`, `input.rs` at v0.8.6),
  neither side of a hunk is a coherent function. Check one side out and port
  from the other with `git show main:<file>`.
- **`mod` lines are where tests vanish.** A module list resolved to the other
  side drops a whole test module without a compile error. Run `ledger.py
  --check --static` after every file.
- **A silent conflict compiles.** Auto-merged files can pair the fork's half
  of a function with upstream's other half: at v0.8.6 a trace wrapper
  returning `Vec` around a body that now returned `Option`, and upstream's
  placement of the input tap replacing the fork's without a conflict. Read the
  auto-merged diff of every file the fork has opinions about.
- **Imported upstream tests assert upstream's behaviour**, where the fork
  diverges. The code change is usually still right: retarget the test rather
  than dropping it, and confirm the retarget fails against a revert of the
  fork's change.
- **The config.** Upstream's parser refuses a key it does not declare, and
  this fork's pruning (IC-05) drops one with a warning, so every fork key has
  to be declared on upstream's side. They are, in
  `src/common/config/fork.rs`, each `#[setting(ignore)]`, so a sync conflicts
  in field lines and not in types.
  config-compat needs the developer's gitignored `dev/` fixtures copied into
  the worktree, or it silently skips the two fixtures that matter most.
- **The Settings window writes the config file.** Its saves stay off until a
  config-compat live run shows a save keeps every fork key and comment.
- **The harness scripts call plain `cargo`.** When a sync needs a newer
  compiler than the machine's stable, run them with
  `RUSTUP_TOOLCHAIN=<version>`.
- **Format only the lines you port.** A file taken from upstream keeps
  upstream's formatting. `just fmt` formats whole files, so after porting into
  an upstream file, check what it changed before committing.

## The format gate across a merge

CI's format job (`test.yml`) checks only the Rust files this fork's own
commits touched in the push: `git log <before>..HEAD --no-merges --not
--remotes=upstream`, intersected with the endpoint diff so a file touched and
then reverted drops out. `just fmt` and `just fmt-check` ask the same question
of `origin/main..HEAD`, plus the working tree. Three things keep a sync merge
out of it: upstream's own commits are reachable from `upstream/*` and
subtracted; the merge commit is skipped, resolution and all; and upstream's
new files are touched by nothing else.

Checked on the v0.8.6 merge by running the gate's commands for a push of
`aa2fbb1f` over `origin/main` (`3964dd7e`): the two endpoints differ in 159
Rust files, and the gate takes 8. They are the files the fork's own commits
since its last push touched, however the merge then resolved them: `build.rs`,
`reactor.rs`, `replay.rs`, `replay_golden.rs`, `reactor/tests.rs`,
`wm_controller.rs`, `sys/process.rs` and `tests/config_compat.rs`. None of
upstream's 46 new files is among them. Seven pass nightly rustfmt;
`tests/config_compat.rs` has two hunks of drift from before the merge.

What it does mean: once a port commit touches an upstream file, the gate
checks all of that file, upstream's lines included. Against the nightly of
2026-08-27, 19 of the 187 tracked Rust files drift at the merge, the fork's
and upstream's alike, and CI takes the newest nightly, which can differ. A
port that has to touch one formats that file in a commit of its own first, so
the port's own diff stays readable.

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

## Decisions taken at v0.8.6

Taken by the lead on 2026-11-22 so the merge could start, each following a
standing decision or the fork's established position; the reasoning for each
is under "Decisions for the lead" in
[upstream-sync-plan.md](upstream-sync-plan.md#decisions-for-the-lead). The next
sync starts from them and reopens one only with a reason. Those marked *Eric*
change what users get and are his to overturn.

1. Workspaces default to `per_display`; upstream's `643ee84f` (shared by
   default) declined.
2. Upstream's `tag.yml`, `docs.yml` and `rust.yml` stay out. *Eric*
3. `rift-cli` stays, as a deprecated shim over `rift`. *Eric*
4. The Settings window is taken, built and reachable, with its saves off until
   a config-compat live run shows a save keeps every fork key. *Eric*
5. The overview, the stack-line tab bar and the menu bar are taken as upstream
   has them.
6. The identity stays `com.performave.rift-plus`, signed as `MACOS_SIGNING`
   says; upstream's `--identifier git.acsandmann.rift` (`c4551653`) and
   `Rift.app` bundle (`92e086d3`) declined, since either would void every
   user's Accessibility grant.
7. The input tap stays at the head of the chain; `80d54f0d` declined.
8. `[settings.mouse]` keeps loading as the fork's table and maps onto the
   merged drag model, with exact modifier matching; upstream's default-on
   fn + move drag is off. *Eric*
9. Drop feedback: the fork's glass overlay, with upstream's drag preview as
   the fallback.
10. Persistence: a schema 6 for the merged format, with readers for the fork's
    schema 3 and upstream's 3 to 5.
11. No `rust-toolchain.toml`; `rust-version` in `Cargo.toml`, CI on stable.
    *Eric*
12. `balance` keeps the fork's window-weighted splits.
13. `next_window` and `prev_window` keep the fork's stack-only cycle.
14. Ghost tiles under participation are suspended, keeping their slot.
15. Native tabs: upstream's AX evidence, with the fork's window-server
    heuristic as a fallback behind one function.
16. One layout tree per workspace, as upstream has it; the fork's per-size
    trees retire.
17. `RUST_TEST_THREADS=1` in `.cargo/config.toml`.
18. Upstream's eviction-ordinal and native-layout recovery (`4309b11b`) stays
    off while the display record runs.

## The workflows come too

Easy to miss, because they are not conflicts and they do not fail until the
merge is *pushed*: upstream ships GitHub Actions workflows, and a sync adds
them to this fork, pointed at upstream's infrastructure and firing on this
fork's pushes.

The v0.5.10 sync brought two. `docs.yml` dispatched a docs rebuild at
`acsandmann/rift-docs` and failed on every qualifying push, and was declined.
`tag.yml` tags any push to `main` that changes `Cargo.toml`, so the sync's own
version bump auto-created and pushed `v0.5.10-plus.1`, which nobody asked for.
It stayed in the tree until the v0.8.6 sync deleted it, together with
upstream's `rust.yml`; this fork's CI is `test.yml`. Upstream's `release.yml`
signs as upstream, publishes to upstream's tap and docs, and has been kept
ours at both syncs, its useful ideas taken as fork commits.

So: after resolving, before pushing, diff `.github/` and decide on each file
deliberately (`git diff --name-status <base> HEAD -- .github/`), then run
`harness/build-release/check.py --check --worktree`, which reports a new
workflow, a write to a repository outside `performave/`, a push that creates
tags, and the release signing contract each `MACOS_SIGNING` mode should
produce.

## Order of operations

1. `git fetch upstream --tags`, then size the sync with a trial merge in a
   throwaway detached worktree. Eric often has another session in the main
   checkout, and a half-merged `main` there is the worst outcome.
2. Record the harness baselines on the pre-merge build.
3. Write the plan, and settle its decisions with the lead before resolving.
4. Merge in a detached integration worktree with rerere on, gate what does not
   compile, bump the version to `<upstream>-plus.1` with its changelog
   section, and commit.
5. Port, one commit and one gate at a time. Each port adds its changelog entry
   and takes its line off the section's "Not ported yet".
6. Decide on every workflow; build-release `--check --worktree` must show no
   regressions.
7. `just check`, then the VM battery and the hands-on pointer pass in
   [vm-harness.md](vm-harness.md). The merge touches the churn, layout and
   input paths those exist for, and `cargo test` will not see a regression
   there.
8. Only then move `main` onto the result, and push.
9. Release it as [releasing.md](releasing.md) says: date the section, `just
   tag`, push.
