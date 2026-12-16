# Merging upstream v0.8.6: the plan

Written 2026-11-22 against fork `main` at `cc1c91bb`, upstream `f13c2513`
(v0.8.6) and the merge base `c345d6a` (v0.5.10). The fork is 422 commits past
the base and upstream 262. [upstream-sync.md](upstream-sync.md) is the playbook
and holds the two standing decisions. [regression-catalogue.md](regression-catalogue.md)
holds the 221 behaviours the fork guarantees, and the ids below (DC-01, FS-03,
…) point into it. This document is the work order: what to do with every
conflicted file, how to reach a compiling tree, how to port each fork
subsystem onto upstream's new structure, and which harness says each port is
done. Fork hashes are 8 characters. `git resign` rewrites unpublished hashes,
so if one is missing, find it by its subject. Since `cc1c91bb`, `main` has
gained two harness commits (`a5262fd6`, `36624e06`, adding
`replay_golden.rs`); they do not change the conflict picture. What each step
actually did, and where this plan turned out wrong, is in
[upstream-sync-log.md](upstream-sync-log.md).

## The shape of the job

`git merge --no-commit --no-ff upstream/main` in a detached worktree of
`cc1c91bb` stops on **85 conflicted files**:

- 75 `UU` and 1 `AA`, holding 392 hunks;
- 7 `UD`, which the fork modified and upstream deleted;
- 2 `DU`, which the fork deleted and upstream modified.

Outside the conflicts, upstream adds 46 files, 41 more merge on their own, and
one is cleanly deleted (`src/actor/reactor/events/focus.rs`). Eight files hold
209 of the 392 hunks:

| file | hunks |
| --- | --- |
| `engine.rs` | 65 |
| `reactor.rs` | 56 |
| `input.rs` | 21 |
| `bsp.rs` | 17 |
| `virtual_workspace.rs` | 16 |
| `window_store.rs` | 12 |
| `spaces.rs` | 12 |
| `reactor/tests.rs` | 10 |

The hunks overstate the argument in one way and understate it in another.

**They overstate it** because 15 of the conflicted files carry no fork
behaviour at all. Compared to the base with whitespace, commas and braces
stripped, the fork's version is identical; the only fork change is the rustfmt
reflow that came in through `75b00800` and the v0.5.10 sync `a7b54698`. For
those 15, taking upstream's side loses nothing:

`src/actor/mission_control.rs`, `src/actor/stack_line.rs`,
`src/layout_engine/systems/scrolling.rs`, `src/model/selection.rs`,
`src/model/tree.rs`, `src/sys/cgs_window.rs`, `src/sys/dispatch.rs`,
`src/sys/display_link.rs`, `src/sys/executor.rs`, `src/sys/gesture.rs`,
`src/sys/haptics.rs`, `src/ui/common.rs`, `src/ui/menu_bar.rs`,
`src/ui/mission_control.rs` and `src/ui/stack_line.rs`.

**They understate it** because upstream did not edit the files the fork
built on. It replaced them:

- **The layout engine.** PR 688 (`eb14120b`) rebuilt the `LayoutSystem` trait
  around `LayoutEdit`, `WindowChange`, `WindowQuery` and `Focus`, and moved
  tree code into `systems/groups.rs` and `systems/tiles.rs`. It keeps **one
  tree per workspace** instead of one per screen size.
- **Reactor changes.** #700 (`7d0e5e3b`) replaced `EventOutcome` with
  `Changes` (`reactor/changes.rs`). #702 (`663c8eff`) moved admission and
  window membership into `reactor/window_lifecycle.rs`.
- **The spaces actor** now owns native topology and gates everything on
  stable revisions: `b02bb337`, and #601 (`4309b11b`).
- **Shared workspaces** became the default: `e963b612`, then `643ee84f`.
- **Slot preservation** keeps a window's leaf through hides, minimises and
  fullscreen (`0677b05b`).
- **Persistence** moved to schema 5 (`79c1b7b0`).
- **Gestures and scrolling** were rewritten (`95cd9bad`).
- **Drag and drop** became actions (`dd4f3d99`).
- **Settings** gained a UI in a separate process (`b391d560`, `b2ded637`),
  backed by a derive-based config (`crates/rift-config-derive`).
- **Mission Control** was rewritten (`dcaaaa8d` and 16 follow-ups).
- **The external `cgs` crate** (0.5.3) took over the stack line and window
  drawing.

The test ledger prices that. `harness/test-ledger/ledger.py --simulate-merge
theirs` keeps 376 of the baseline's 970 test ids and loses **262 of the 347
fork tests**:

- 245 are deleted, 203 of them from `src/actor/reactor/tests.rs`;
- 17 stop compiling because `mod` lines went with upstream's side.

`--simulate-merge ours` leaves 7 files with unbalanced braces: `reactor.rs`,
`events/drag.rs`, `managers.rs`, `spaces/tests.rs`, `engine.rs`,
`persistence/tests.rs` and `bsp.rs`. That is the interleave problem described
under ground rules: neither side can be taken whole in those files.

## Resolution tally

Each file's own entry, under [Per-file entries](#per-file-entries), gives the
reasoning.

| resolution | files |
| --- | --- |
| **KEEP OURS** (apply upstream's hunks by hand) | 19 |
| **TAKE THEIRS + RE-PORT** (start from upstream, port the listed fork behaviours back) | 41 |
| **TAKE THEIRS** (nothing of the fork's to keep) | 20 |
| **RE-HOME** (upstream deleted the file; its fork logic moves) | 5 |

**KEEP OURS (19):**

- **Workflows:** `.github/workflows/release.yml`; `docs.yml` and `rust.yml`
  stay deleted.
- **Top level:** `README.md`, `rift.default.toml`.
- **Protocol:** `crates/rift-protocol/src/lib.rs`, `queries.rs`.
- **Binaries:** `src/bin/rift-cli.rs`, `src/bin/rift.rs`.
- **Module lists:** `src/actor.rs`, `src/sys.rs`, `src/ui.rs`.
- **`sys`:** `src/sys/event.rs`, `screen.rs`, `axuielement.rs`,
  `service.rs`, `window_server.rs`.
- **Other:** `src/model/server.rs`, `src/actor/reactor/replay.rs`.

**TAKE THEIRS + RE-PORT (41):**

- **Build and protocol:** `Cargo.toml`, `crates/rift-client/src/lib.rs`,
  `crates/rift-protocol/src/commands.rs`.
- **Config and admission:** `src/actor/config.rs`, `src/model/app_rules.rs`.
- **Input:** `src/actor/input.rs`, `src/model/hidden_window_placement.rs`,
  `src/actor/reactor/events/drag.rs`.
- **Spaces:** `src/actor/spaces.rs`, `src/actor/spaces/tests.rs`,
  `src/model/virtual_workspace.rs`, `src/actor/reactor/events/space.rs`,
  `src/actor/wm_controller.rs`.
- **Window lifecycle:**
  - `src/actor/reactor/events/window.rs`, `native_tabs.rs`,
    `events/window_discovery.rs`, `main_window.rs`;
  - `src/model/window_store.rs`, `tx_store.rs`;
  - `src/actor/app.rs`, `src/actor/window_notify.rs`.
- **Reactor core:**
  - `src/actor/reactor.rs`, `reactor/tests.rs`, `events/command.rs`,
    `animation.rs`, `managers.rs`, `query.rs`, `utils.rs`, `testing.rs`;
  - `src/model/reactor.rs`.
- **Layout engine:** `src/layout_engine/engine.rs`, `systems.rs`,
  `systems/bsp.rs`, `systems/traditional.rs`.
- **Persistence:**
  - `src/layout_engine/engine/persistence/{mod,restore,snapshot,storage,tests}.rs`;
  - `src/model/floating_position_store.rs`.
- **Logging:** `src/common/log.rs`.

**TAKE THEIRS (20):**

- the 15 formatting-only files listed above (two of them, `cgs_window.rs` and
  `ui/stack_line.rs`, are `UD`: accept the deletion);
- `Cargo.lock`, regenerated;
- `src/sys/hotkey.rs`, `src/model/space_activation.rs`,
  `src/layout_engine/systems/stack.rs` and `src/layout_engine/workspaces.rs`.

**RE-HOME (5):**

- `src/common/config.rs`, into `src/common/config/types.rs` and `parse.rs`;
- `src/actor/drag_swap.rs`, into `src/actor/drag.rs`;
- `src/sys/display_churn.rs`, as a slim fork module fed by the spaces actor;
- `src/actor/reactor/events/outcome.rs`, into `reactor/changes.rs`;
- `src/layout_engine/engine/persistence/reconcile.rs`, into
  `persistence/restore.rs`.

## Ground rules for whoever resolves

### Where and how

- **Never in the main checkout.** Use one integration worktree, detached,
  owned by the merge lead (`git worktree add --detach …`).
- **The integration line.** It is the merge commit plus one commit per port,
  Conventional Commits, rebased linearly. Engineers work in their own detached
  worktrees at the integration tip and hand commits to the lead. There are no
  branches, as the playbook says.
- **Upstream moves.** Turn rerere on in the integration worktree, so a
  re-merge onto v0.8.7 replays the resolutions.

### Resolving a file

- **Do not resolve an interleaved file hunk by hunk.** In `reactor.rs`,
  `engine.rs`, `bsp.rs`, `input.rs`, `managers.rs`, `events/drag.rs`,
  `spaces/tests.rs` and `persistence/tests.rs`, git paired unrelated
  functions, so neither side of a hunk is a coherent function.
  - TAKE THEIRS: `git checkout --theirs -- <file>`, then port from `git show
    main:<file>`.
  - KEEP OURS: `git checkout --ours -- <file>`, then apply `git diff c345d6a
    upstream/main -- <file>` by hand.
- **Mod lines are where tests vanish silently.**
  - `src/actor/reactor.rs` must keep `mod desktop_match; mod display_archive;
    mod display_record;` and `mod testing;`, and `mod fullscreen_slots;` until
    that module is retired.
  - `src/actor.rs`: `drop_overlay`, `external_dock`, `tile_halo`; drop
    `drag_swap`.
  - `src/ui.rs`: `drop_overlay`, `tile_halo`.
  - `src/sys.rs`: re-add `display_churn` (the merge silently dropped it), and
    keep `external_dock`, `lifecycle`, `osax`, `osax_supervisor`,
    `scripting_addition`, `trace`.
- **Formatting.** A file taken from upstream keeps upstream's formatting.
  Format only the lines you port, with `just fmt`, which formats only changed
  files. Never `cargo fmt --all` (AGENTS.md). CI's format gate skips the merge
  commit itself.

### Keeping score

- **Declines.** Every upstream commit declined inside a resolution goes under
  "Declined from upstream" in `CHANGELOG.md`, in the same commit.
- **The ledger is the progress meter.**
  - Run `ledger.py --check --static` after every file.
  - Run the full `--check` once the tree builds.
  - A fork test that cannot come across gets a `retired.toml` entry with a
    reason that names what pins the behaviour now: a test, `harness:<name>`,
    or `none`.
  - The merge is not done while either check fails.
- **Imported upstream tests will assert behaviour the fork diverges from.**
  Retarget them rather than deleting them, and confirm the retarget fails
  against a revert of the fork's fix (playbook).

## Order of operations

### Phase 0: toolchain and guard rails

Upstream needs Rust 1.100.0: `cgs` 0.5.3 calls `AtomicUsize::try_update` in
`compositor/preview/capture.rs`. It is installed here as `cargo +1.100.0`,
but this machine's `stable` is 1.94.1, and `just dev` and `just check` run
plain `cargo`.

1. In the merge commit, add a `rust-toolchain.toml` pinning `1.100.0` (a lead
   decision, below).
2. Pin `toolchain: 1.100.0` in `test.yml` and `release.yml`. Today they take
   `dtolnay/rust-toolchain@stable`, which floats.
3. The nightly rustfmt for the format gate stays nightly.
4. The baselines to check against are already recorded on `main`:
   - `harness/build-release` was recorded with `--also-check-toolchain 1.100.0`;
   - `harness/config-compat` at `0.5.10-plus.9+a51dbac`;
   - `harness/test-ledger` at `v0.5.10-plus.9-5-ga22e05e`;
   - `harness/trace-golden`.
5. Every VM harness records its baseline on the pre-merge build in the same
   sitting as its check (harness/README.md).

### Phase 1: a merge commit that compiles

The goal is a tree that builds with every fork subsystem either already
ported or **switched off behind a temporary cargo feature** `pending-port`
(default off). Each port then removes its gate. A gated test reports in the
ledger as `cfg`'d out, which is a FAIL, so the ledger counts down to done and
nothing is lost quietly. Keep the merge commit itself free of behaviour
changes, so it can be bisected.

1. **Mechanical sides.**
   - Check out theirs for the 20 TAKE THEIRS files, and for the upstream half
     of the 41 TAKE THEIRS + RE-PORT files.
   - Check out ours for the 19 KEEP OURS files and apply upstream's hunks.
   - Delete `docs.yml` and `rust.yml` again (`git rm`), and the 5 RE-HOME
     files.
2. **`Cargo.toml`.**
   - Upstream's dependencies, workspace (`crates/rift-config-derive`, `exclude
     = ["cgs"]`) and profiles.
   - The fork's AppKit features: `NSAccessibility`, `NSAnimationContext`,
     `NSGlassEffectView`, `NSPanel`, `NSStringDrawing`, and `NSColorSpace`,
     which upstream also added. The drop overlay and tile halo need them.
   - `version = "0.8.6-plus.1"`.
   - Regenerate `Cargo.lock` with one non-`--locked` `cargo +1.100.0 check`.
3. **Minimum re-homes so the fork-only modules resolve:**
   - `Color` (with `new`, `to_nscolor`) from the fork's deleted
     `ui/stack_line.rs` moves into `ui/common.rs`, and the four imports in
     drop_overlay and tile_halo are repointed;
   - `display_churn` as a slim module ([display ports](#b-the-display-record-on-upstreams-spaces-actor-and-reactor));
   - `SLSMainConnectionID()` becomes `cgs::compositor::main_connection()`
     where the merge leaves it: one call in `screen.rs` (about line 867) and
     the import and call in `space_switch.rs` (lines 20 and 303). Upstream's
     `skylight.rs` no longer declares it; `window_server.rs` and
     `sys/window_notify.rs` merged onto `main_connection` already.
4. **The config surface first, ungated.** Add every fork-only settings struct
   to upstream's `types.rs`, with the fork's defaults and `#[setting(ignore)]`
   ([config](#d-the-config)). Add the fork's command variants to
   `commands.rs` too, with `#[command(skip)]` until the catalog question is
   settled: the developer's bindings and `src/cli.rs` name them.
   - Reason: upstream's `deny_unknown_fields` otherwise rejects the
     developer's config, and rift then runs on the defaults.
   - Gate: `harness/config-compat/run.py --check`, offline, must pass before
     the merge commit is made.
5. **Gate what does not compile yet** behind `pending-port`:
   - `display_record.rs`, `display_archive.rs`, `desktop_match.rs`;
   - `fullscreen_slots.rs`;
   - `tile_halo` (actor and UI), `drop_overlay` (actor and UI);
   - the fork's reactor function groups in
     [reactor core](#the-reactor-core-700-702);
   - the fork's tests that call removed APIs.

   `external_dock`, `scripting_addition`, `osax`, `osax_supervisor`,
   `space_switch`, `trace`, `lifecycle`, `cli` and `status` should compile
   with small fixes and stay ungated.
6. **Record the merge state.**
   - `cargo +1.100.0 check --all-targets`.
   - `ledger.py --check`, for the list of what is gated.
   - `build-release/check.py --check --worktree --toolchain 1.100.0
     --also-check-toolchain stable`.
   - Commit the merge.

### Phase 2 onward: ports in dependency order

Risk is how much fork behaviour rides on the port and how little `cargo test`
sees of it. Ports 1–4 are small and unblock the rest. Port 3 is small but
high-stakes, because it decides whether anyone's saved layout loads. Start
the investigation for port 9 in parallel, since it is the longest.

| # | port | depends on | risk | gate |
| --- | --- | --- | --- | --- |
| 1 | config surface and fork hotkey actions ([d](#d-the-config)) | — | medium | config-compat `--check` + `--live-check`; `ledger --static` |
| 2 | protocol and CLI ([e](#e-the-cli-and-the-ipc-protocol)) | 1 | low | cli-contract `--check`; build-release `binaries` |
| 3 | persistence: fork schema-3 reader, saves, restore-at-start ([i](#i-persistence)) | 1 | **high** for every user's `layout.ron` | unit persistence; persistence-restart; trace-golden load stage |
| 4 | trace replay onto the new `Event` ([g](#g-the-trace-replay-harness)) | 2, 3 | medium | trace-golden `--check`; ledger traces |
| 5 | layout-engine re-ports ([layout engine](#the-layout-engine-pr-688)) | 1 | high | unit engine/bsp; layout-ops; trace-golden |
| 6 | slot preservation and tree walkers ([c](#c-slot-preservation-replacing-fullscreen_slots)) | 5 | high | fullscreen-slots; window-lifecycle; unit |
| 7 | reactor core: focus, space commands, IC-02/IC-12, write pacing, lifecycle ([reactor core](#the-reactor-core-700-702)) | 5, 6 | **high** | focus-warps; admission-rules; window-lifecycle; space-workspace; unit |
| 8 | input, drag, overlay ([a](#a-inputrs-and-the-drag-model)) | 5, 7 | **high** | hotkeys-input; pointer-resize; drag-drop; `scripts/handson.py` |
| 9 | display record and SA callers ([b](#b-the-display-record-on-upstreams-spaces-actor-and-reactor), [h](#h-the-scripting-additions-callers)) | 3, 5, 6, 7 | **highest** | display-churn battery parity; standby-lock `gate-633`; multi-display-static; screen-geometry-docks; scripting-addition; `just churn` on the host last |
| 10 | build, release, workflows, version | — | medium | build-release `--check --worktree --toolchain 1.100.0`; selftest's upstream case |
| 11 | performance pass | all | low | harness/performance |

Several harnesses named above are still being written, untracked in the main
checkout: admission-rules, cli-contract, display-churn, drag-drop,
focus-warps, fullscreen-slots, hotkeys-input, layout-ops,
multi-display-static, performance, persistence-restart, pointer-resize,
screen-geometry-docks, scripting-addition, space-workspace, standby-lock and
window-lifecycle. Before a harness gates a port, it must be committed and must
pass its `--selftest`. The four that are committed today (build-release,
config-compat, test-ledger, trace-golden) gate from day one.

The merge is not landed until three things hold:

- the VM battery and a hands-on pointer pass are clean (playbook step 4;
  catalogue "Using it to design a harness" 5);
- `rift --version` on the machine says `0.8.6-plus.1` (memory
  fixes-not-live-until-installed);
- `CHANGELOG.md` has its declines and the `[0.8.6-plus.1]` section, which CI
  requires to agree with the tag, `Cargo.toml` and `Cargo.lock`.

## Hard ports

### (a) `input.rs` and the drag model

**Start from upstream's `input.rs`.** It is the new skeleton:

- Mission Control overview input;
- binding modes (`7117abff`, `89387232`) and modifier combinations
  (`4edbc814`);
- the horizontal mouse warp (`951eef09`);
- the gesture filter, which moved to `actor/gesture.rs` and `sys/gesture.rs`
  (`95cd9bad`);
- the drag publisher (`dd4f3d99`, `d796756d`, `f15643d3`);
- `KeyDown` always subscribed, for the wake guard (`cca39f07`).

The FFM listen-only change `901103cd` and its revert `3ee0a28c` cancel out.

The fork's own lines, about 590, sit in a dozen separable pieces. Most of them
came into this file with the v0.5.10 sync `a7b54698`, from the fork's old
`event_tap.rs`. Resolving from ours would mean re-porting 26 upstream
commits. Drags now travel as these upstream events:

- `Event::ModifierMouseDown`;
- `DragMotion` / `DragMotionPending`;
- `DragCancel`;
- `MouseUp(MouseButton)`.

The fork's `MouseDragged`, `MouseModifierDragBegin`, `MouseModifierDrag` and
`MouseEdgeDragBegin` go away, except as replay shims (TR-06).

#### Decide first

These are lead decisions, listed again at the end.

- **Tap placement.**
  - The silent conflict: upstream `80d54f0d` (#614) changed `event_tap.rs`
    from `HeadInsertEventTap` to `TailAppendEventTap`. That file auto-merged
    byte-identical to upstream, so the merge reverses IN-02 without a single
    marker.
  - Head (IN-02) means no tap installed earlier can swallow rift's hotkeys.
  - Tail lets HID remappers such as Hyper-key tools rewrite events before rift
    sees them.
  - Recommended: head, behind a named `pub(crate) const INPUT_TAP_PLACEMENT`
    with a test (`input_tap_is_inserted_at_the_head_of_the_chain`), and decline
    `80d54f0d`. Make it a setting if Hyper-key users matter.
  - Both sides tap at `CGTapLoc::HIDEventTap`, so IN-02's wording
    (`kCGSessionEventTap`) needs correcting.
- **Config home.** Upstream's `[settings.drag_drop]` covers the fork's
  `[settings.mouse]`.
  - Recommended: add `MouseAction::Resize` plus `edge_resize`, `edge_grab_px`
    and `takeover_float_drags` to `DragDropSettings`.
  - Add a `migrate_legacy_mouse` in `parse.rs`, modelled on
    `migrate_legacy_window_snapping`, that moves `settings.mouse.*` across.
  - Keep the fork's exact modifier match (DR-15). Upstream accepts a superset.
  - Upstream's default is on (`fn` + move); the fork's was off. The
    developer's explicit Cmd+Alt move/resize is unaffected either way.

#### Steps

1. **sys.**
   - `event.rs`: KEEP OURS (the traced `MOUSE_STATE`, `LAST_MOUSE_UP_WAS_LEFT`
     FO-11, `KEY_PRESSED_SINCE_MOUSE_UP` IN-03, `post_synthetic_left_mouse_up`
     DR-13). Rename the override thread-local to `TEST_MOUSE_STATE`, which
     upstream's `Reactor::new_for_test` sets.
   - Take theirs for `gesture.rs`, `haptics.rs` (on `multitouch`) and
     `hotkey.rs`.
   - `hidden_window_placement.rs`: combine upstream's sliver test with the
     fork's other-screen rule (`1c02aee7`, DR-10).
2. **Drag model.**
   - In `model/drag.rs`: `DragKind::ModifierResize`, `DragKind::EdgeResize
     {horizontal, vertical}`, and `DragCommit.pointer`.
   - In `actor/drag.rs`: `begin_modifier` accepts Resize; resize kinds never
     hit-test (UI-02: a resize is not a drop).
   - The fork's `drag_swap.rs` geometry maps onto upstream's:
     - `drop_action` is `classify_zone(frame, p, 0.25)` +
       `resolve_action(zone, Swap)`, the same middle half and the same
       triangles;
     - `edge_direction` becomes a new `classify_edge` for cross-space drops
       (DR-06);
     - bound the nearest-target fallback to the fork's 24 px `GAP_GRACE`
       (DR-02);
     - decline `7936260c`'s source-tile `Move(dir)` zones, and render only
       validated targets (UI-02);
     - decline upstream's stack-sibling drop targets in `drop_scene_windows`
       (`engine.rs:419`, DR-03).
   - The overlap scorer and `window_snapping.drag_swap_fraction` die. Upstream
     deletes that table on load, so its five tests retire with "replaced by
     zone classification".
3. **`input.rs`.** Check out theirs, then port in this order:
   - **The DR-24 mask** (`a7b54698`, explained in `07a6bfc0`), per the
     checklist below.
   - **DR-15 capture** (`e8468072`, `1e35ac4d`, `3646b882`): the exact-match
     predicate; `ModifierMouseDown` gains `window: Option<WindowServerId>`
     from `mouse_window_hint`; keep the INFO lines for failed starts
     (`a44182c3`, `4dbdda6c`, TR-07).
   - **DR-23 edge grab** (`003aa089`, `a20d3bc5`): `tile_edge_at`,
     `tile_frames` and `Request::SetTileFrames` stay in the tap, because the
     press must be swallowed inside the callback. Pass `&state.mouse_settings`
     in and never re-borrow `state` (the `a20d3bc5` panic).
   - **DR-13 takeover** (`1c02aee7`): `pending_float_grab`,
     `SetFloatDragStrips`, `maybe_begin_float_takeover`.
   - **DR-22** (`003aa089`): store every sample in upstream's publisher, keep
     `MODIFIER_DRAG_INTERVAL` = 8 ms as the minimum gap between
     `DragMotionPending` wakes for captured sessions, and publish the release
     location before `MouseUp`.
   - **IN-03 and FO-11** (`a9e39c5c`, `8b872b35`, `100bdd06`): the
     `note_key_pressed` and `note_mouse_up` calls.
   - **TR-04:** the `tap` and `warp` acts.
   - **Drop:** stack-line hit testing (`952fc178` removed the indicator),
     `SetDragActive`, `Event::MouseDragged`, and the base's swipe and scroll
     recognisers.
4. **Reactor glue**, done with the reactor-core port.
   - **`ModifierMouseDown`:** resolve the window with `window_for_press`
     (`e754a999`, DR-25) rather than `window_id_under_cursor`; begin resizes
     with `ResizeEdges::from_press` and `movable_edges` (`194dc99a`,
     `c70ddfe1`), `origin_frame_for_drag` (`476942aa`) and
     `forget_inferred_minimums_for_resize`.
   - **`DragMotion`:** `handle_mouse_modifier_drag`, with arranges marked
     `during_drag` and `Presentation::Resize` (DR-16–DR-21: `bd01c52f`,
     `be45877a`, `d5b6117e`, `425e8e47`, `573ea60a`).
   - **`MouseUp`:** drain the latest sample as a final write that is never
     coalesced (`e3514079`, `b9bd2ab7`, `7445cc01`), then `finish_drag`, with
     DR-06/DR-07 (`relocate_window_with_drop`, the pointer's display), DR-10
     (`follow_floating_position`, not `store_floating_position`) and DR-12
     (`seam_fitted`).
   - **Frame pushes:** `sync_tile_frames` and `sync_float_drag_strips` push
     only participating leaves on active spaces.
   - **The overlay:** the fork's glass panel renders behind upstream's
     `DragManager::sync_preview`, drawing `DropTarget.preview_area` (UI-01).
     Upstream's CGS `drag_preview` is the fallback when the panel is off or
     `NSGlassEffectView` is missing (UI-04). Force `drag_drop.preview` off
     while `ui.drop_overlay.enabled`, or two overlays draw.
5. **Event serde.** Remove `#[serde(skip)]` from `ModifierMouseDown`,
   `DragMotion` and `DragCancel`. Add legacy deserialisers in `replay.rs` for
   unit `MouseUp`, `MouseDragged` and the two `MouseModifierDrag*` variants,
   all of which the seven `tests/traces` fixtures contain (TR-06).

#### The mask checklist

Event types by CGEventType bit, in `build_event_mask`, `gesture::EVENT_MASK`,
`CGS_EVENT_GESTURE` and `CGS_EVENT_DOCK_CONTROL`. Add `BUTTON_MASK = 0x1E` and
`DRAG_MASK = 0xC0`.

| event (bit) | subscribed when | why |
| --- | --- | --- |
| LeftMouseDown (1), RightMouseDown (3) | always | traced mouse state, native-drag acquisition, DR-13/DR-15/DR-23 |
| LeftMouseUp (2), RightMouseUp (4) | always | IN-03 |
| LeftMouseDragged (6), RightMouseDragged (7) | whenever event processing is on, **whatever `drag_drop` says** | DR-24 |
| MouseMoved (5) | upstream's conditions | — |
| KeyDown (10) | always | wake guard, IN-03 |
| KeyUp (11), FlagsChanged (12) | upstream's conditions | — |
| ScrollWheel (22), gesture (29), dock control (30) | `gesture::EVENT_MASK` when gestures are on or the overview is open | — |
| OtherMouse (25–27) | never | — |

Pin it by rewriting `mask_tracks_enabled_features_without_a_mouse_baseline`,
the name DR-24's coverage cites, to assert these literals:

- `0x41E` with everything off;
- `0x4DE` with processing on;
- `mask & 0xDE == 0xDE` with each of `edge_resize`, takeover and `action2 =
  Resize` alone.

Add `a_claimed_gesture_swallows_press_drag_and_release`, and retarget
upstream's `mask_tracks_mouse_feature_enablement` rather than dropping it.

**Gates:**

- unit tests;
- hotkeys-input (its TAPCHAIN table checks placement);
- pointer-resize, whose `tap-claims` guard is the live DR-24 check. It greps
  the event and settings names above, so update it;
- drag-drop;
- `scripts/handson.py` in the VM, the pass that caught the v0.5.10 break.

DR-22's 8 ms interval is unit-tested only.

### (b) The display record on upstream's spaces actor and reactor

**Upstream's model, as it now stands.**

- **The spaces actor** (`src/actor/spaces.rs`, rewritten in `b02bb337` and
  `4309b11b`) owns native topology. It forwards a snapshot only after two
  identical coherent samples and 350 ms of window-server quiet
  (`observe_stable_topology`).
- **While topology is not authoritative:** the actor drops
  `WindowServerAppeared`/`Destroyed`, the reactor quarantines window, frame,
  drag and layout-command events (`should_quarantine_unstable_topology`), and
  `write_window_frame` refuses.
- **Mappings.**
  - workspace → desktop: `VirtualWorkspace.space`;
  - desktop → display: the engine's `space_display_map` and
    `display_last_space`, rewritten by `update_space_display` on every
    snapshot, which also pins `preferred_display` and `home_space`;
  - window → workspace: `WindowStore`, reconciled by
    `reassign_window_to_authoritative_space`, with `4309b11b`'s eviction
    ordinal and native-layout recovery.
- **Global mode only:** `reconcile_workspace_placements`, then
  `place_workspace` (departure and restoration by display UUID) and
  `balance_display_workspaces`.
- **per_display mode** returns nothing to a display that comes back. That is
  why the record stays.

**Steps.**

1. **Pin per_display.**
   - `#[default]` sits on `WorkspaceMode::Global` in `config/types.rs`
     (`643ee84f`) and applies whenever `[virtual_workspaces]` exists without
     `mode`; `impl Default for VirtualWorkspaceSettings` already says
     PerDisplay.
   - Move `#[default]` back, decline `643ee84f`, retarget
     `workspace_mode_defaults_to_global_and_round_trips`.
   - Make `display_archive_enabled()` mean `restore_display_layouts && mode ==
     PerDisplay`, with a WARN when both global and restore are set.
2. **Spaces-actor additions.**
   - Re-emit the acts `display_reconfig`, `screen_refresh` and
     `display_churn_end [rev, rev, true]` in the shapes
     `harness/display-churn/observe.py` and `chaos.churn_intervals_wall` parse
     (TR-04).
   - Feed the slim `display_churn` module from `handle_display_reconfig_event`
     and from physical changes, but not from identity-loss churn, which
     follows every `space destroy` and would trip DC-43/DC-44.
   - Keep `since_windows_last_moved` (`SLSGetDisplayReconfigureTimeWhenWindowsLastMoved`,
     auto-merged into `skylight.rs`) and `since_display_change` (DC-14, DC-42).
     macOS 27 reaps desktops 3–11 s after the 350 ms quiet ends.
   - Add `display_space_order` (Mission Control order, before upstream's sort
     by id) to `ForwardedSpaceState`.
   - Add `Event::SpaceMadeByRift{space, display}`, sent after each
     scripting-addition create, so the actor's `last_known_display_space_ids`
     knows the stand-ins. This is derived from the code and not reproduced
     live: without it, a main-display takeover (DC-52) reads the first stand-in
     as a 1:1 replacement, and two stand-ins make every sample ambiguous, which
     wedges the forwarder.
   - Restore serde on `ForwardedSpaceState` (TR-05).
   - SP-03/SP-04/SP-05 need no code: upstream's identity rules cover them.
     Port their seven tests onto upstream's `Rig`.
3. **Plumbing.**
   - Config keys (`restore_display_layouts`, `displaced_windows`,
     `space_target`, `space_switch_method`, `space_switch_animation`,
     `external_docks`).
   - `Event::DisplayHomingDeadline` and `ArrangeAfterDisplayMoved` (DC-41)
     come back.
   - Every `EventOutcome` use becomes `&mut Changes` (see [reactor core](#the-reactor-core-700-702)).
   - Engine wrappers:
     - `snapshot_current_layout[_lightly]` over `snapshot_string`;
     - `restore_layout_from_snapshot` with `RestoreRequest.from_space`
       re-added;
     - `take_workspaces_of` / `drop_unindexed_workspaces` in
       `virtual_workspace.rs` (DC-24, PE-04), keeping slotmap entries because
       upstream indexes `self[id]` everywhere;
     - `user_floating` in `WindowStore`.
   - The rename table is in the per-file entry for `display_record.rs`.
4. **One remap helper.** `remap_native_space(old, new)` moves
   `last_screen_frames`, calls `on_space_remapped` (so deactivation, SP-11,
   follows) and calls `layout_engine.remap_space`. Use it in upstream's remap
   loop and in the record's three remap sites. In upstream's loop, skip:
   - a source a standing record or pass knows (desktop_match owns those,
     DC-16);
   - a target that is a made or litter desktop;
   - SP-06's destroyed-on-command desktop within 10 s (`8ad03772`).
5. **Hooks, in `handle_authoritative_space_snapshot` order.**
   - **On `display_set_changed`**, after the Mission Control hold and before
     `resolve_saved_spaces`: `record_arrival` (DC-18/19/32/33/34), then
     `record_departure` and `settle_after_departure` (DC-05/06/09/10/12/15/21/31/36/37/38).
     Take the pre-churn snapshot here, since the quarantine froze the model at
     pre-churn state.
   - **Before the command-space-only return:** `note_display_set` (DC-07,
     DC-11, DC-14, DC-17, DC-22, DC-39, the DC-09 wake recheck).
   - **Before `display_space_ids` is replaced:** `note_desktops_moved`
     (DC-49).
   - **After the `update_space_display` loop:** `begin_display_homing`,
     `retire_made_desktops` (DC-23/24), `reconcile_record` with desktop_match
     (DC-01/16/25/53/54), and the float and tile modes (DC-02/03).
   - **After `finalize_space_change`:** `settle_displaced_windows`, plus an
     old-vs-new `active_window_spaces` diff that drives aftercare
     (`correct_straggler_after_return`, DC-29/30),
     `keep_record_window_off_an_unknown_display` and
     `note_window_appeared_while_away` (DC-20/53). The diff is needed because
     upstream drops `WindowServerAppeared` during every topology invalidation.
   - **Elsewhere:** `advance_display_homing` after dispatch,
     `recheck_after_wake` on `SystemWoke`, and the
     `WindowRemovedPreserveFloating` pre-churn capture (DC-26/35).
6. **Keep upstream off the record's desktops.**
   - `balance_display_workspaces`, `place_workspace` and
     `reconcile_workspace_placements` are already inert under per_display.
     Add `if self.display_archive_enabled() { return; }` anyway, so a later
     default flip cannot run them beside the record.
   - Call `update_space_display` only for a display's shown desktop, or add a
     setter that touches only `space_display_map`. Calling it for every
     desktop leaves `display_last_space` on the last one listed, which restore
     reads.
   - Skip `4309b11b`'s eviction and native-layout recovery while the record is
     on; keep it when the record is off (DC-04).
   - On an ambiguous replacement with the record on, accept the sample
     without remaps after the retry burst and let desktop_match pair. This
     wedge is unverified live.
   - Borrowed-desktop detection can hold the post-move snapshot about 1 s,
     against `HOMING_DEADLINE` of 3 s.
7. **Tests.** Port the 62 `display_archive` tests, the litter tests in
   `floating_placement`, the 9 `desktop_match` tests (they need only their
   `mod` line) and the `display_churn` clock test.
8. **Gates, in order.**
   - Unit tests.
   - The VM battery (`scripts/chaos.py`): every churn scenario and the
     float/tile `matrix`, with `check_no_desktop_leak`,
     `check_no_workspace_leak` and `check_slot_order`, as a `vm-ab` A/B
     against the pre-merge build.
   - harness/display-churn.
   - harness/standby-lock `gate-633` with its `-norestore` control. It reads
     `releases_lifecycle_refresh_quarantine`, which upstream removed, so
     retarget it to the revision.
   - Last, `just churn` on the host (DC-57).

**What shared mode would need first.** The record would have to be keyed by
`VirtualWorkspaceId` and display UUID, and transfer workspaces instead of
remapping desktops. It would also have to reconcile with arrival balancing and
`b2f93252`'s seeding, give every window move one owner, and pass the
display_archive suite, the battery and `gate-633` under `mode = "global"`.

### (c) Slot preservation, replacing `fullscreen_slots`

**Upstream's mechanism.** Verified against `0677b05b` and v0.8.6.

- **The trigger.** `WindowStore::is_temporarily_unavailable(wid)` is true when
  any of these holds:
  - the AX element was invalidated;
  - the window is minimised;
  - the window is not admitted, unless `manage = false`;
  - it is native-fullscreen suspended (`NativeFullscreenTransition::Suspended
    | ExitObserved`).
- **The event.** `Reactor::reconcile_window_membership`
  (`reactor/window_lifecycle.rs`) turns that into
  `LayoutEvent::WindowSuspended`.
- **The engine.** `LayoutEngine::suspend_window` (`engine.rs`) calls
  `layout_system.set_window_participation(wid, false)`, drops the window's
  active floating entry without unfloating it, and clears focus.
- **Geometry** skips non-participating leaves (bsp's `inactive` set,
  `update_participation` in `systems.rs`).
- **Edits.** `LayoutSystem::edit` refuses a Drop when either side is not
  participating, and `WindowFocused` is ignored for an unavailable window.
- **The return.** `WindowAdded(space, wid)` sets participation again.
- **Not persisted.** Participation is `#[serde(skip)]` and is recomputed at
  discovery.
- **Cmd+H** reaches the store through `WindowServerHidden` (`3bf1cde1`) and
  `mark_window_hidden`. **Unverified:** that a hidden app's windows are
  suspended rather than removed. If harness/fullscreen-slots shows Cmd+H
  losing its slot, add app-hidden to `is_temporarily_unavailable`.

**The fork's entries against it.**

| entries | under upstream's design | what to do |
| --- | --- | --- |
| FS-01, FS-08 | subsumed: the leaf never leaves, and commands move it like any leaf | keep their tests as regression tests |
| FS-14 | subsumed: suspend keeps the floating mark | keep the test (`a_minimized_float_comes_back_floating`) |
| FS-02, FS-04 | likely subsumed, as long as the *first* announcement suspends rather than removes | test both orders |
| FS-03 | upstream's `observe_native_departure` (`suitable == Some(false)` and no fullscreen record) covers it | keep the tests |
| FS-05 (`f6369dd`) | needs a guard | un-suspending on an order-in during a desktop switch requires `window_space` to agree |
| FS-10 (`3c938e7b`) | needs a re-port | `frame_needs_reasserting` on `WindowStore`'s record forces the write on return even when the frame cache says it is in place |
| FS-06, FS-07, FS-09 | become display-record rules (port 9) | the record moves suspended leaves with their tree; a restore keeps participation; aftercare sends a carried window home |
| FS-11, FS-12 | layout engine | bsp `keep_fullscreen`, the gaps test |
| FS-13 | reactor | self-fullscreen by resize, `7d49cb0e`, `96055784` |
| WL-07–WL-10, the ghost rule | see the decision below | |

Of the 18 `fullscreen_slots` tests, retire those that pin the snapshot
mechanism, naming the surviving behaviour tests as replacements in
`retired.toml`. Port those that pin behaviour (FS-06–FS-09, FS-11).

**The ghost rule.** WL-10 lives in `untile_ghost_tiles`, `ghost_tiles`,
`may_untile_ghosts` and `untile_ghosts_before_arrange`, run from
`update_layout` (`a8d5a9ca`, `164aef98`, `397a150`). Today it untiles a tiled
window the window server is not drawing on a shown user desktop. Under
participation it should **suspend** it instead, which keeps the slot for a
window that comes back, such as Spotify's. WL-10's real guarantee, no empty
tile, still holds. This is a lead decision. Either way the rule must skip
leaves that are already suspended.

**Tree walkers that must skip non-participating leaves.** This is fork code
outside upstream's systems; upstream's systems already skip them. They are:

- **Tile halo:** `flash_tile_halo`, `flash_opened_window_if_tiled` in
  `reactor.rs`, and `actor/tile_halo.rs`. Never flash a suspended window.
- **Directional focus:** the fork's cross-display hop and
  `directional_focus_skips_floating` in the engine's `focus_with` (FO-17).
- **Drop targets:** `evaluate_drop_target`, `drop_preview_for`,
  `stack_members_of`, and the frames `sync_tile_frames` sends to the tap.
- **The display archive and record:**
  `windows_on_space_in_layout_order`, `cluster_windows_after_selection` and
  desktop_match's evidence.
  - Keep suspended leaves in the recorded trees, so they return to their slot.
  - Leave them out of pairing evidence, so a fullscreen window does not vote
    for its old desktop.
- **`is_tiled` in `query windows` (IC-09):** a participating leaf.
- **The stack cycle (LE-13):** skip suspended members.
- **`balance`, `rotate`, `mirror`:** weigh participating windows only
  (LE-11).
- **The ghost rule:** as above.

**Order.**

1. Engine and systems come from upstream, in the layout-engine port.
2. Delete `fullscreen_slots.rs` and the minimise restore in
   `events/window.rs`.
3. Port FS-05 and FS-10.
4. Convert the walkers, one commit each, each with a test that a suspended
   leaf is skipped.
5. Ghost rule.
6. Gates: harness/fullscreen-slots, recorded before the port (Cmd+H gap
   included) and checked after; harness/window-lifecycle; unit tests.

### (d) The config

**Upstream's config now.**

- **The files.** `src/common/config/` splits into:
  - `types.rs`: every struct, 25 of them `deny_unknown_fields`;
  - `parse.rs`: `Config::parse`, `parse_config_file` and the migrations;
  - `schema.rs`;
  - `document.rs`: `toml_edit` writes for the settings UI;
  - `tests.rs`.
- **The derive.** `crates/rift-config-derive` derives `ConfigSchema` and
  `ConfigEnum` with `#[setting(...)]`, where `#[setting(ignore)]` hides a
  field from the UI, and derives `CommandCatalog` with `#[command(group,
  label, order, sample, skip, alias)]` on every command variant.
- **Parsing.** `parse_config_file` reads a `toml::Value`, runs the migrations
  (`migrate_legacy_resize_bindings`, `migrate_legacy_window_snapping`, which
  silently deletes `[settings.window_snapping]`, and
  `migrate_legacy_stack_line`), then `try_into`. Any unknown key rejects the
  whole file.
- **Bindings.** These become `binding_mode_specs`, per binding mode
  (`7117abff`), and a binding may be a sequence (`6fd55c16`).
- **Duplicates.** A shortcut that appears twice in a keymap fails the file.
  That is config-compat's "already wrong today" finding 6, where the fork
  keeps both.
- **Healing.** Upstream's `3ca08fea` "config healing" is a 14-line tweak to
  that parse, not an unknown-key repair.

**IC-05 must be re-ported, or the merge is unshippable.** A fork key that an
older or newer build does not know would again reject the developer's whole
file, and rift would run on the defaults. Re-implement `b3fb178` inside
`parse_config_file`, before `try_into`:

1. Prune the `toml::Value` against the derived schema.
2. Log one WARN per dropped key.
3. Leave values of the wrong type as errors.

This is structurally simpler than the fork's text-span cutting, and it also
fixes config-compat's findings 1 (the cut takes a table header) and the
inline-table case. Port the three fork tests:

- `an_unknown_key_is_dropped_rather_than_rejecting_the_config`;
- `an_unknown_key_with_a_multi_line_value_is_dropped_whole`;
- `a_malformed_value_is_still_an_error`.

**The keys.** Of the developer's host config, 29 keys exist in no upstream
struct. All of them go into `types.rs` with the fork's types and defaults.
Fork-only types to carry: `DisplacedWindows`, `DropOverlaySettings`, `Easing`,
`EasingName`, `LayoutRestoreSettings`, `MouseButton`, `MouseSettings`,
`SpaceCommandTarget`, `SpaceSwitchAnimationSettings`, `SpaceSwitchMethod`,
`TileHaloSettings`. Mark them `#[setting(ignore)]` unless the lead wants them
in the settings UI.

| key(s) | fork type, default | merged home | ids |
| --- | --- | --- | --- |
| `settings.mouse_follows_focus_blacklist` | `Vec<String>`, `[]` | `Settings` | FO-12 |
| `settings.space_switch_method` | `SpaceSwitchMethod` (gesture/auto/scripting_addition), gesture | `Settings` | SP-13, SA-05 |
| `settings.space_target` | `SpaceCommandTarget`, pointer | `Settings` | SP-08 |
| `settings.space_switch_animation.{enabled, duration_ms, easing}` | false, 250, `Easing` default | new struct in `Settings` | SA-07 |
| `settings.restore_display_layouts` | bool, true | `Settings` | DC-04 |
| `settings.displaced_windows` | spaces/float/tile, spaces | `Settings` | DC-01–DC-03 |
| `settings.layout_restore.{on_start, max_age_secs, autosave_secs}` | false, 120, 60 | new `LayoutRestoreSettings` | PE-01, PE-05 |
| `settings.mouse.{modifier, action1, action2, takeover_float_drags, edge_resize, edge_grab_px}` | unset, none, none, false, false, 8 | `DragDropSettings` plus `migrate_legacy_mouse` (lead decision), or a kept `[settings.mouse]` | DR-13, DR-15, DR-23 |
| `settings.window_snapping.drag_swap_fraction` | 0.3 | gone with the overlap scorer; turn upstream's silent deletion into a WARN | DR-01 |
| `settings.layout.directional_focus_skips_floating` | false (developer: true) | `LayoutSettings` | FO-17 |
| `settings.layout.move_across_displays` | true (false if the table header is absent: config-compat finding 5; fix the asymmetry) | `LayoutSettings` | FO-17 |
| `settings.layout.external_docks` | `["com.ejbills.DockDoorPro"]` (`[]` if absent) | `LayoutSettings` | LE-18 |
| `settings.ui.drop_overlay.{enabled, corner_radius, clear_style, tint, follow_rate}` | false, 10, false, none, 0.35 | new struct in `UiSettings` | UI-01–UI-05 |
| `settings.ui.tile_halo.{enabled, on_float, on_open, grow, thickness, corner_radius, duration_ms, tile_color, float_color, stack_depth}` | false, true, true, … | new struct in `UiSettings` | UI-06, UI-07 |
| `virtual_workspaces.app_rules[].only_first_window` | false | `AppRule`, plus `app_has_tiled_window` in the match context | WL-06 |
| `virtual_workspaces.mode` | (fork has none) | upstream's `WorkspaceMode`; move `#[default]` to `PerDisplay` | standing decision |

`app_rules[].ax_role` and `manage` are already in upstream's schema; keep
WL-03. Upstream's `animation_easing`, `focus_follows_mouse_disable_hotkey`,
`window_insertion_point` and the scrolling gesture extras exist on both sides.

**The hotkey actions.** The command enums are in
`crates/rift-protocol/src/commands.rs` on both sides. Port each fork-only
variant into upstream's enums with a `#[command(...)]` attribute (`sample =
…` for those with arguments):

- **LayoutCommand:** `Rotate(RotateDegrees)`, `Mirror(MirrorAxis)`,
  `ToggleWorkspaceLayout`, `DestroyWorkspace`.
- **ReactorCommand:** `SwitchToSpace`, `MoveWindowToSpace`, `CreateSpace`,
  `DestroySpace`, `RestoreDepartureLayout`, and `AutosaveLayout`,
  `RecordTrace`, `DumpTrace` (mark the last three `#[command(skip)]`).
- **WmCmd:** `DestroyWorkspace`.

The developer binds seven of these. `Balance` exists on both sides with
different semantics (LE-11; lead decision).

**Other config pieces.**

- **IC-06** (`2f78a13`): compare with upstream's `7b8db22d` (#671). The fork
  counts a rule as a duplicate only when its whole matcher repeats. Keep
  `rules_may_share_a_matcher_field_and_only_a_repeated_whole_matcher_is_flagged`.
- **`rift execute config save`.** Upstream has no `Config::save`.
  - Option 1: re-port the fork's serialiser.
  - Option 2 (better): route it through `document.rs`, which keeps comments;
    today's save drops all 315 comment lines (config-compat).
- **The settings UI.** It reads the derived schema and writes the file
  through `toml_edit`.
  - **Unverified:** that a UI save leaves fork-only keys untouched. Add a
    config-compat live case before the UI ships.
- **The config actor** (`src/actor/config.rs`): take upstream's (`b7e7f452`
  revision-checked snapshots, settings source). Re-add the fork's "applied" /
  "rejected, nothing applied" log lines.
- **Gate.** `harness/config-compat/run.py --check` against
  `0.5.10-plus.9+a51dbac` must show no regression on the developer's two
  configs. Every intended change, such as `[settings.mouse]` moving or
  `window_snapping` going, gets a `documented.json` entry. Then
  `--live-check` in the guest.

### (e) The CLI and the IPC protocol

**Where each side's CLI lives.**

- **Upstream:** the whole client is in `src/bin/rift-cli.rs` (1,271 lines).
  `src/bin/rift.rs` has only `service` and the WM flags. The server side is
  `src/ipc.rs`, `src/ipc/cli_exec.rs` (subscribe-cli, `aba4de89`) and
  `src/ipc/subscriptions.rs`.
- **The fork:**
  - the client tree is in `src/cli.rs` (fork-only), shared by both binaries
    (IC-01, `02d0366`, `8e0d45b7`);
  - `src/bin/rift-cli.rs` is a 68-line deprecated shim;
  - `rift` also carries `sa`, `status` (`src/status.rs`, IC-03) and
    `service`.

**KEEP OURS for both binaries.** Port upstream's seven CLI commits into
`src/cli.rs`:

- `rift settings` (`b391d560`, `b2ded637`);
- `query binding-mode` (`b8fe58ea`);
- `execute binding-mode <mode>` (`254925ed`);
- `layout switch-preset-column-width [--backwards]` (`95cd9bad`);
- `load-layout --scope displays` and `LayoutEngine::validate_file` in place of
  `load` (`79c1b7b0`);
- the `binding_mode_changed` and `config_changed` event names;
- `layout balance` (`e536f3c5`), which the fork already has.

**The protocol** (`crates/rift-protocol`).

- **`commands.rs`:** take theirs, with `CommandCatalog` and `CommandArgument`,
  and re-port the fork variants as in (d).
- **`queries.rs`:** union. The fork adds `is_tiled` (IC-09), `space_ids`
  (IC-08) and the minimum size (`8339813`); upstream adds
  `externally_managed`, `display_uuid`, `is_focused`, `backing_scale`,
  `is_visible_space` and others. All are `#[serde(default)]`, so old clients
  still parse.
- **`lib.rs`:** union of re-exports (`MirrorAxis`, `RotateDegrees`).
- **`transport.rs`, auto-merged:** upstream adds the requests
  `ApplySettingsSource`, `ClaimWindow`/`ReleaseWindow` (#639),
  `GetBindingMode`, `GetSettingsSource`, `InitializeSettings`,
  `ReloadSettingsSource` and `SetShortcutRecording`. The fork adds none.
- **`events.rs`:** adds `BindingModeChanged` and `ConfigChanged`.
- **`crates/rift-client`:** take theirs (the claims client, settings, binding
  modes). Keep `DEFAULT_SERVICE_NAME = "com.performave.rift-plus"` with the
  `git.acsandmann.rift` fallback (IC-04, `0fbca152`). The settings process
  and `examples/owner.rs` inherit it, and the merged `src/sys/mach.rs`
  already registers the fork's name.
- **IC-02** ("a command that did nothing says why and exits 1") must ride
  `dispatch`'s `Err` through `finish(changes, …, error)` into the IPC reply.
  Verify with cli-contract's argv and execute sections.

**Gate.**

- cli-contract `--check`, which covers help pages, argv, queries, execute,
  events and `protocol.json`.
- build-release `binaries`: every `rift-cli` path must be accepted by `rift`
  with the same help.

### (f) The 262 fork tests

Grouped by what they test, with what each group waits on.

| group | tests | waits on | approach |
| --- | --- | --- | --- |
| display record: `display_archive` 62, `desktop_match` 9 (uncompiled: only the `mod` line is missing), `spaces/tests` 7, `display_churn` 1, `virtual_workspace` remap 1 | 80 | (b) | onto `Reactor::new_for_test`, `space_state_event*`, `forwarded_space_state`, `next_test_topology_revision` and the spaces `Rig`; `desktop_match` comes back in phase 1 |
| slots and lifecycle: `fullscreen_slots` 18, `hidden_but_tiled` 11, `closed_but_left_behind` 3, `native_tabs` 7, `a_minimized_float_comes_back_floating` | 40 | (c) | retire the snapshot-mechanism `fullscreen_slots` tests (replacements: upstream's `restoring_minimized_window_retiles_survivor_without_focus_change`, `known_window_server_appearance_restores_same_workspace_after_fullscreen`, `fullscreen_restore_uses_live_rekeyed_window_id`, `suspended_members_preserve_slots_and_geometry_in_every_backend`); port the behaviour ones |
| focus and warps: `mouse_follows_focus` 24, `unmanaged_focus` 6, `child_window_focus` 2, `focus_display_measures_from_a_fullscreen_display_with_the_menu_bar` | 33 | reactor core | mostly mechanical: events in, warp requests out; early |
| floats: `floating_placement` 21 | 21 | layout engine floating, (b) for the litter cases | |
| drag, drop, overlay, resize: 18 top-level drop tests, 3 resize (`a_modifier_resize_carries_the_neighbour_with_it`, `a_slow_apps_report_delivered_after_the_release_is_not_a_refusal`, `a_window_that_refuses_its_size_is_given_at_least_that_size`), `drag_swap` 2, `ui/drop_overlay` 2 | 25 | (a) | the two `drop_overlay` UI tests need only the `mod` line; `drag_swap`'s move to `actor/drag.rs` |
| layout engine: `engine` 11, `bsp` 8 | 19 | layout engine | per-size copy tests retire (one tree per workspace) |
| halo: `halo_on_open` 7, 3 top-level, `ui/tile_halo` 6 (uncompiled) | 16 | (c) walkers | `tile_halo`'s 6 need only the `mod` line and `Color` |
| admission: `admission` 3, `float_frames_are_never_invented` 3, `removal_scrubs_every_tree` 1 | 7 | #702 | onto `window_lifecycle` |
| persistence | 6 | (i) | |
| config | 6 | (d) | |
| space commands (5 top-level: IC-02, SP-08, SP-10) | 5 | (h) | |
| display layout (4 top-level: DC-26, DC-27, DC-28, the hidden-desktop frame report) | 4 | reactor core, (b) | |

**Mechanics.**

- Upstream's `testing.rs` replaces the fork's helpers, apart from two fork
  additions in `Request` matching (`VerifyWindowAlive`,
  `SetDragNotificationSilence`) and `register_app_for_test` in
  `main_window.rs`. The fork side changed 7 lines.
- The breakages a ported test meets:
  - `Event` names and payloads: `SpaceStateChanged` carries upstream's
    `ForwardedSpaceState`, `MouseUp` takes a button, the drag events changed;
  - `EventOutcome` assertions become `Changes`;
  - `LayoutEngine` calls (`slot_of`, `restore_slot`, `windows_on_space_in_layout_order`);
  - `WindowStore` setters.
- Port a group in the same commit as its behaviour, and keep each test's name,
  because the catalogue's Coverage lines cite names.
- `[[moved]]` rules in `retired.toml` follow whole prefixes; for example,
  `drag_swap::tests::*` to `drag::tests::*`.
- Each retirement needs a reason and a replacement. "Temporarily" is refused.

**Hygiene (BR-07, BR-08).**

- Upstream isolates tests from the window server in its own way: `aa295be1`
  (#640) and `cda9a6e1` (#679), and `6101a78a` (#638) runs one thread through
  a new `.cargo/config.toml` (`[env] RUST_TEST_THREADS = "1"`).
- Keep the fork's `live_answer` seam in `window_server.rs` and upstream's
  overrides side by side.
- The ledger's default-threads run must set `RUST_TEST_THREADS` explicitly,
  since `[env]` does not override a variable already set.
- Upstream re-added `cfg(test)` splits in `spaces.rs` (lines around 404, 609,
  830–905), which BR-08 forbids. Either move its fullscreen-range convention
  into `live_answer` stubs, or record the exception.
- `tests/settings_native.rs` (`harness = false`) skips itself unless
  `--ignored`, so a bare `cargo test` in CI is fine.

### (g) The trace replay harness

`src/actor/reactor/replay.rs` is KEEP OURS: the fork's 978-line open-loop
replay against upstream's 93-line recorder. Its one upstream change is
`serialize_to_string(&Default::default())` (`79c1b7b0`). `src/sys/trace.rs`
(the 32 MB flight-recorder ring, `trace::observe` and `trace::act`) is
fork-only and compiles as is.

The contract the merged build must keep is written down in
`harness/trace-golden/README.md`, "Cross-merge risk: the trace header". It
covers the four header lines, the `Event` variants and the reactor commands
the corpus uses, and the symbols `replay_golden.rs` needs. Cite it. Against
upstream's `Event`, it breaks in five places:

1. **Variants the corpus uses that upstream lacks:** `MouseDragged`,
   `MouseModifierDragBegin`, `MouseModifierDrag` and
   `WindowServerVisibilityChanged` (now `WindowServerHidden`/`Unhidden`,
   `3bf1cde1`). `MouseUp` became `MouseUp(MouseButton)`.
2. **`#[serde(skip)]` is back** on `SpaceStateChanged`,
   `WindowServerFocusChanged`, `WindowServerDestroyed` and
   `WindowServerAppeared`, and on `WindowServerHidden`/`Unhidden`. This is
   exactly TR-03, which the last merge nearly lost. Remove the skips, and
   derive serde on `ForwardedSpaceState` and on the drag payloads.
3. **Header config:** upstream has `binding_mode_specs` where traces have
   `key_specs`. The lenient loader drops unknown fields and defaults missing
   ones, and reports a `header-leniency` NOTE.
4. **Header layout:** schema-2 snapshots load through upstream's own
   migration. Schema-3 ones need the fork schema-3 reader from
   [(i)](#i-persistence), or every churn fixture and the whole VM corpus fail
   to load.
5. **`Windows` and `Transactions` headers:** `WindowStore` (+1,700 upstream
   lines) and `TxSnapshotEntry` changed. The lenient loader drops what no
   longer reads, so expect the divergence point to move earlier.

**Plan.**

1. A legacy layer in `replay.rs` rewrites old lines:
   - unit `MouseUp` becomes `MouseUp(Left)`;
   - `MouseDragged` becomes `DragMotion`;
   - `MouseModifierDragBegin` becomes `ModifierMouseDown`, and
     `MouseModifierDrag` becomes `DragMotion`;
   - `WindowServerVisibilityChanged` becomes `Hidden` or `Unhidden`;
   - old `ForwardedSpaceState` gets defaulted fields.
2. Build the replay reactor with upstream's `Reactor::new`. Keep
   `replay_trace`, the `ReplayReport` fields, `ReplayWrite`,
   `DESERIALIZE_THREAD_HANDLE` and `legacy_windows_discovered`, and keep the
   message formats `replay_golden.rs` parses.
3. Keep every `trace::observe` wrapper in the KEEP OURS `sys/` files, and add
   one to each upstream function that replaced a wrapped fork function (for
   example `get_window_with_transient`). A question the recording never heard
   is answered live and reported.
4. Keep the TR-02 and TR-04 act vocabulary that every harness greps:
   `record_members`, `pass_done`, `reconcile`, `modifier_drag_end`, `tap`,
   `warp`, `hidden_tile_untiled`, `native_tab` and the rest.
5. Re-add the fork-only reactor commands that traces carry (`rotate`,
   `mirror`, `record_trace`, `autosave_layout`), via (e).

**Gate.**

- `python3 harness/trace-golden/run.py --check` against the newest `main`
  baseline. `load-failed` and `divergence-earlier` are FAILs; NOTEs before
  the divergence point are read one by one.
- Once understood, record the merged build's own baseline.
- The ledger asks per trace that `recorded_traces_replay_cleanly` still finds
  all seven fixtures.

### (h) The scripting addition's callers

Upstream has no scripting addition at all, and its only space switching is the
gesture `SwitchSpace(direction)` (`window_server::switch_space`). The fork's
`src/sys/space_switch.rs` is untouched upstream, so SP-07, SP-12, SP-13 and
SA-05 arrive as they are (`3646b882`, `c008ee60`, `cd148f3e`, `55845a24`,
`586eda6a`). What must be re-attached:

1. **Config types** (`SpaceSwitchMethod`, `SpaceSwitchAnimationSettings`)
   move into `types.rs`, as in (d).
2. **Arms in upstream's `dispatch`**, each taking `changes` and returning
   `Err` for IC-02 failures:
   - `SwitchSpace`, with `space_switch_method`;
   - `SwitchToSpace`: a global index from the live
     `managed_display_spaces_in_order`, never from the id-sorted snapshot
     (SP-07); the teleport with its verdict byte (SA-05); the gesture
     fallback (SP-12/SP-13); `AlreadyShowing` calls
     `arrive_on_already_shown_space`;
   - `MoveWindowToSpace` (SP-10);
   - `CreateSpace` (SP-08/SP-09), followed by `SpaceMadeByRift`;
   - `DestroySpace` (SP-06);
   - `RestoreDepartureLayout` (DC-53).
3. **After `finalize_space_change`:** `follow_space_switch_across_displays`
   and `focus_window_sent_to_arrived_space`, gated on `!recovering` instead
   of the removed lifecycle flag.
4. **SA-06** lives in `payload.m` only. Keep `src/osax/` close to yabai.
5. **SA-07:** `apply_space_switch_animation` in upstream's
   `update_service_config`.
6. **Startup.**
   - Take upstream's `ae900cd1` (`run_on_start` only after ready).
   - Spawn the osax supervisor in the same post-ready block, after
     `execute_startup_commands`, so `STARTUP_GRACE` still counts from the
     user's own `sa load` (SA-08).
   - Keep `warn_if_sudoers_rule_is_stale` early (SA-10).
   - `sa load` triggers ReloadConfig and then `update_service_config`
     (SA-09).
7. **Gates.**
   - Unit tests: `scripting_addition`, `osax`, the supervisor and
     `space_switch`; these survive the merge.
   - The re-ported `space_commands_report_that_they_need_the_scripting_addition`.
   - harness/scripting-addition and harness/space-workspace.
   - chaos `show_desktop`.
   - `window-move-tests.py`, `destroy-landing-test.py` and
     `desktop-move-test.py` in the 27.2 guest.
   - SA-06 and SA-07 by hand, since they need a trackpad.

### (i) Persistence

**Upstream** (`79c1b7b0`, schema 5):

- `PersistedLayout.schema_version` defaults to 0 when absent.
- **Layout state** lives inside each workspace (`WorkspaceLayoutState`: one
  active tree plus its size; trees from old multi-size files are kept as
  `obsolete` and retired).
- **The legacy `workspace_layouts` map** is keyed `(SpaceId,
  VirtualWorkspaceId)`. It is accepted only below schema 3:
  `migrate_workspace_layouts` fails with "legacy layout state in schema 3"
  at 3 and above.
- **Floating positions** migrate below schema 4.
- **`topology.rs`** `resolve_saved_spaces` proves saved desktop ids against
  the live inventory.
- **When it saves and restores.** Restore at startup happens only with
  `--restore` (`load_for_startup_restore`), and saving only on
  `save-and-exit` (`save_current_layout`).
- **Participation is not saved**: `#[serde(skip)]` on bsp's `inactive`.

**The fork** (schema 3, `936ec54b`):

- `workspace_layouts` is keyed by workspace id alone. Its 2→3 migration
  rewrites only those keys, and `floating_positions` keys open with the same
  two elements (PE-08).
- It saves on SIGTERM and every `autosave_secs` (`src/sys/lifecycle.rs`,
  `2c3ed7fc`), and restores at start when `layout_restore.on_start` is set,
  within `max_age_secs` (PE-01, PE-05 `11cc4f1`).
- It prunes desktops never shown (PE-02 `a443eee`) and detached workspaces
  (PE-04 `d7e9618`).

**The collision.** Both formats call themselves schema 3, and they are not
the same format. A fork schema-3 file fails upstream's parse, because the
legacy map expects pair keys. Even if it parsed, `migrate_workspace_layouts`
would reject legacy state at 3. So:

- **every fork user's `~/.rift/layout.ron` is refused**, and startup quietly
  falls back to a fresh layout ("Could not restore master file … starting
  with a fresh layout");
- **every schema-3 trace fails to load**: both churn fixtures and the whole
  VM corpus (trace-golden).

**Plan.** Start from upstream's persistence: take theirs for `mod.rs`,
`restore.rs`, `snapshot.rs`, `storage.rs` and `tests.rs`, and re-home
`reconcile.rs`.

1. **A fork-schema reader in `snapshot.rs`.**
   - Recognise the fork's file by shape: a `workspace_layouts` whose keys are
     bare workspace ids.
   - Move each entry into `workspaces[id].layout_state`: the active size's
     tree as `layout`, the other sizes' trees as `obsolete`.
   - Convert the fork's three-element `floating_positions` keys into
     upstream's schema-4 store.
   - Continue as for schema 4.
   - The same path must serve `LayoutEngine::deserialize_snapshot_from_str`,
     which trace headers use.
2. **Write a schema number neither side has used: 6** (lead decision). A
   rollback to a fork build then refuses the file instead of misreading it,
   and nothing has to tell two "3"s apart on every load thereafter.
3. **Port the behaviours.**
   - **PE-01:** `lifecycle.rs`'s `save_on_termination` and
     `save_periodically` call `save_current_layout`.
   - **PE-05:** `layout_restore.on_start` and `max_age_secs` drive
     `load_for_startup_restore`, and an aged snapshot still restores desktops
     and modes.
   - **PE-02:** upstream's `fd9ec80e` (#570) saves never-shown workspaces
     instead of pruning them, which meets the guarantee. Retarget
     `save_prunes_desktops_never_shown_and_the_file_loads` to "saves and
     loads".
   - **PE-04:** `drop_unindexed_workspaces` before save. Upstream's
     `validate_persisted_topology` rejects unindexed entries, which is the
     autosave-dies-on-one-orphan class.
   - **PE-03:** check that per_display `remap_space`'s deletions take their
     layout state; keep the test.
   - **PE-06, PE-07:** re-projection order; let unreported saved windows go
     after discovery. These live in upstream's `matcher.rs`.
   - **PE-08:** the fork's schema 2 is the base's, so upstream's own schema-2
     reader applies. Retarget
     `a_schema_2_layout_file_migrates_its_workspace_keys`.
   - **WL-05 at restore:** the `set_user_floating` call from `reconcile.rs`
     (`2c3ed7fc`) moves into upstream's restore match, with `user_floating`
     re-added to `WindowStore`
     (`restore_gives_the_saved_tiled_state_the_standing_of_a_manual_choice`).
   - **Participation:** since it is not saved, a restart while a window is
     minimised or in fullscreen must re-suspend it at discovery.
4. **The display record's persisted pieces** are `space_display_map` and
   `display_last_space`, both still in upstream's file. The record itself is
   in memory.
5. **Gates.**
   - Unit persistence: the fork's six and upstream's.
   - harness/persistence-restart: SIGTERM, `kill -9`, a service restart, ages
     on both sides of `max_age_secs`, a schema-2 file, and a fork schema-3
     file. Add that last case if it is missing.
   - trace-golden: no `load-failed`.

### (j) The `cgs` crate in place of `cgs_window.rs`

**What `cgs` 0.5.3 is.** A compositor UI toolkit over SkyLight (`app`,
`compositor`, `controls`, `drawing`, `menu`, `tabs`, `text`, `view`,
`window`, `settings`), plus `compositor::{G_CONNECTION, main_connection}`.

- **What upstream uses it for:** the settings UI, the overview, the stack
  line as a native tab bar, and the drag preview.
- **What it replaces:** `src/sys/cgs_window.rs`, and 19 declarations from
  `skylight.rs`:
  - `SLSMainConnectionID`;
  - `SLSNewWindowWithOpaqueShapeAndContext`, `SLSOrderWindow`;
  - `SLSSetWindow{Alpha,Level,SubLevel,Opacity,Property,Resolution,Shape,Tags,BackgroundBlurRadius,BackgroundBlurRadiusStyle}`;
  - `SLSClearWindowTags`, `SLSReleaseWindow`, `SLSFlushWindowContentRegion`,
    `SLWindowContextCreate`;
  - `CGSNewRegionWithRect`, `CGRegionCreateEmptyRegion`.

**What the fork added to the window-server bindings.** Exactly one new
extern: `SLSGetDisplayReconfigureTimeWhenWindowsLastMoved` (`8851663a`,
DC-14), and it auto-merged into `skylight.rs`. The fork's other +483 lines in
`window_server.rs` are functions over declarations upstream still has:

- the `live_answer` test seam;
- `onscreen_raised_windows` (LE-18);
- the `trace::observe` wrappers;
- child-window and same-app focus (FO-14, FO-16);
- order-in reads (FS-04).

**No vendoring and no `cgs` fork is needed.** The fixes are:

- the two `SLSMainConnectionID()` call sites the merge leaves, in
  `screen.rs` and `space_switch.rs`, become `main_connection()`;
- `CgsWindow` users (`ui/mission_control.rs`, `ui/stack_line.rs`) go with
  upstream's versions;
- `src/osax/payload.m` declares its own symbols and is untouched.

**The costs.**

- `cgs` fixes the toolchain at 1.100 or later.
- It owns `G_CONNECTION`, so the catalogue's harness idea "under `cfg(test)`,
  `G_CONNECTION` panics" can no longer live in the connection: an external
  crate is not compiled under rift's `cfg(test)`. Enforce BR-07 through
  `live_answer` instead.
- It is a crates.io dependency with a build script. `Cargo.lock` pins it;
  review its `build.rs` and licence once.

### The layout engine (PR 688)

**Upstream's structure, verified.** `LayoutSystem` now has:

- **participation:** `window_participates`, `set_window_participation`;
- **layout lifecycle:** `create_layout`, `clone_layout`, `remove_layout`,
  `contains_layout`;
- **geometry:** `prepare_layout`, and `calculate_layout(screen, stack_offset,
  constraints, gaps, stack_line)`;
- **queries:** `selected_window`, `window_in_direction`, `windows(layout,
  WindowQuery::{All, Visible, Selection, Stack(w)})`, `contains_window`,
  `has_any_fullscreen_node`;
- **focus:** `focus(layout, Focus::{Select, Ascend, Descend, Direction})`;
- **membership:** `update(WindowChange::{Add, Remove, RemoveAndRebalance,
  Replace, CloseApp, Resize{old, new, screen, gaps}})`;
- **edits:** `edit_layout(layout, LayoutEdit::{Move, Split, Fullscreen
  {within_gaps}, Swap, ReorderTab, Drop{source, target, action},
  Group(Join | ConsumeOrExpel | Stack | Unstack | Unjoin), Resize, Rebalance,
  ToggleOrientation})`.

Drops take `WindowDropAction::{Swap, Stack, Insert(dir), Move(dir),
ConsumeOrExpel(dir)}`. Shared tree code is in `systems/groups.rs` and
`systems/tiles.rs`. A workspace owns one tree (`workspaces.rs`,
`WorkspaceLayoutState`); the engine holds no virtual-workspace state
(`671ab23f`).

**Start from upstream** for `engine.rs`, `systems.rs`, `bsp.rs`,
`traditional.rs`, `stack.rs`, `tree.rs`, `selection.rs`, `workspaces.rs` and
`scrolling.rs`. For `scrolling.rs` the fork's change is formatting only, and
upstream's version is the one to take outright. Its `2a73a800` and
`2c43f528` (#648) stop the fork's bug where off-screen columns are written at
negative x and macOS moves them onto the display to the left.

**What to port back** (fork commits → new home):

- **LE-01, one leaf per window** (`063df32`, `0f3dfbe`, `3646b88`): upstream's
  `b5f198c7` (#489) and `fdb1179b` (#581, layout-scoped traversal) attack the
  same bug. Port the three bsp leaf tests and `removal_scrubs_every_tree`, and
  fix only what fails.
- **LE-02, LE-03, per-size copies and shape matching** (`d6a3442`,
  `e70fd76`, `3253cf6`): moot, because there is one tree per workspace.
  - Retire `a_copied_layout_leaves_each_window_one_leaf_in_the_copy` and the
    shape tests with that reason.
  - Keep DC-26 (a stack and its order survive an attach) as a harness check:
    layout-ops at two screen sizes; display-churn.
- **LE-04, the mode toggle round trip:** port
  `toggling_bsp_to_stack_and_back_restores_the_tree` against upstream's
  `replace_layout_mode`.
- **LE-05–LE-07, minimum sizes learnt by observation** (`0d65e87`, `9ca4bb5`,
  `a6c1d10`, `04d4ad3`): the engine's `note/relax/forget_observed_min_size`
  feed upstream's `WindowLayoutConstraints` (`constraints.rs`), instead of a
  side table read at layout time.
- **LE-11, balance:** keep the fork's weighting by window count in
  `LayoutEdit::Rebalance`, or take upstream's per-axis evening (`e536f3c5`).
  Lead decision; the tests are `balance_gives_a_row_of_three_equal_thirds`
  and `balance_shares_each_split_by_the_windows_on_each_side`.
- **LE-12, rotate and mirror** (`e846807`): new `LayoutEdit::Rotate` and
  `LayoutEdit::Mirror` in bsp and traditional, `Unsupported` elsewhere; four
  bsp tests.
- **LE-13, the stack cycle.** Upstream's `NextWindow`/`PrevWindow` cycle every
  visible window of the workspace. The fork walks `WindowQuery::Stack
  (selected)` and does nothing outside a stack (yabai's `stack.next`). This
  regressed at the last merge for exactly this reason, so keep the fork's:
  `next_previous_cycle_the_hidden_members_of_a_stack`.
- **LE-14:** `ToggleWorkspaceLayout` (`75b0080`).
- **LE-15:** floating mode ignores floating rules (`3df5fa5`).
- **LE-16:** arrange when shown, handed-over desktops, `arrange_pending`;
  these are reactor `managers.rs` work.
- **LE-17:** orientation is never re-derived; verify with layout-ops'
  portrait case.
- **DR-01, DR-05, insert beside the target on an edge drop** (`0e9edc4`,
  `30398f8`): upstream's `WindowDropAction::Insert(dir)`. Port
  `inserting_beside_a_target_splits_it_without_duplicating_the_window`.
- **DR-17, DR-19, DR-20, boundary moves** (`bd01c52`, `be45877`, `c70ddfe`,
  `41a8028`, `844d22e`, `bd9529c`): bsp `move_edge_to` goes behind
  `WindowChange::Resize`. Five bsp tests.
- **FS-11, FS-12:** bsp `keep_fullscreen`, and
  `a_lone_window_filling_its_tile_is_not_made_fullscreen` (`13d376b`).
- **FO-05–FO-07, FO-17:** focus history (`6399846`, `af6e797`, `0cbb91c`),
  plus `move_across_displays` and `directional_focus_skips_floating` in
  `focus_with` (`194d5bb`). The last merge's plain union swallowed this
  guard.
- **Floats:** DC-13 (`47717ef`), DC-48 and DC-50 (`23def02`,
  `a_stored_float_frame_off_the_screen_is_written_onto_it`).
- **WL-06:** `only_first_window`.
- **Native-tab and display-record helpers:** with their ports.

**Gates.** Unit tests (engine, bsp, and upstream's systems participation
tests), harness/layout-ops (every operation in six modes at two sizes), and
trace-golden.

### The reactor core (#700, #702)

**Upstream's reactor.** `reactor.rs` is 6,313 lines, with these submodules:

- `changes` (`Changes`, `SpaceChange`, `Presentation`);
- `claims` (#639);
- `managers` (`LayoutManager::commit`, `DragManager`);
- `transient_focus`;
- `window_lifecycle` (admission, membership, retire and replace identity);
- `gesture`, `native_tabs`, `query`, `animation`, `transaction_manager`,
  `main_window`, `utils`, `replay`.

The flow is `handle_event` → `handle_event_inner` → `dispatch(event, &mut
changes) -> anyhow::Result<()>` → `finish(changes, focused, error)`.

**The fork's reactor additions.** `reactor.rs` adds 79 functions, and 78 of
them exist nowhere upstream. **Port them into fork-owned submodules**, each
hooked into `dispatch` or `finish` at a named call site, rather than back into
`reactor.rs`. Then the next sync conflicts in a handful of call sites instead
of 56 hunks.

- **`focus_warps.rs`** (FO-01–FO-13):
  - `follow_focus_with_mouse`, `follow_dock_click_with_mouse`,
    `click_landed_on_the_dock`;
  - `pay_pending_focus_warp`, `hand_focus_back_after_last_window`;
  - `focus_window_sent_to_arrived_space`, `retake_focus_for_sent_window`,
    `note_window_sent_to_space`, `note_switch_toward_sent_window`;
  - `mouse_follows_focus_allowed_for` / `_permitted_for_app`,
    `focus_change_is_pointer_driven`, `follow_space_switch_across_displays`,
    `focused_window_is_unmanaged`.

  Hook through `Changes`' `post_arrange_mouse_warp`, `focus_warp`,
  `mouse_warp` and `display_warp`.
- **`drop.rs`** (DR-01–DR-14), behind `DragManager`:
  - `evaluate_drop_target`, `drop_action_for`, `drop_preview_for`;
  - `preview_drop_region`, `preview_insert_frame`, `hide_drop_region`;
  - `sticky_drop_action`, `release_drop_pin_if_landed`,
    `hold_if_dragged_across_spaces`;
  - `stack_members_of`;
  - the `sync_*` pushes;
  - `assert_seam_finish`.
- **`modifier_resize.rs`** (DR-15–DR-21, LE-05):
  - `begin_mouse_modifier_drag`, `begin_mouse_edge_drag`,
    `handle_mouse_modifier_drag`;
  - `movable_edges`, `origin_frame_for_drag`,
    `forget_inferred_minimums_for_resize`;
  - `confirm_refusal`, `window_for_press`.
- **`space_commands.rs`** (SP-06–SP-13, IC-02):
  - `arrive_on_space`, `arrive_on_already_shown_space`;
  - `create_space_after`, `move_focused_window_to_space`,
    `space_command_target`;
  - `fail_command`.
- **`ghosts.rs`** (WL-07–WL-13):
  - `ghost_tiles`, `untile_ghost_tiles`, `may_untile_ghosts`;
  - `retire_ax_destroyed_window_if_hidden`;
  - `readmit_rejected_window`, `admitted_root_for`.
- **`floats.rs`** (DC-42, DC-48, DC-49, DR-10):
  - `refresh_floating_frames_from_window_server`,
    `rescue_floats_left_off_screen`;
  - `live_frame_for`, `settle_held_window`, `schedule_rearrange`,
    `note_desktops_moved`.
- **The halo** (UI-06, UI-07): `flash_tile_halo`,
  `flash_opened_window_if_tiled`, `window_opening_into_tree`.
- **Tracing** (TR-04): `note_frame_change_for_flight_recorder`,
  `note_explicit_window_intent`.

**`EventOutcome` → `Changes`** (`outcome.rs` RE-HOME):

- `post_arrange_focus_warp` maps to upstream's `post_arrange_mouse_warp`.
  Keep the fork's meaning: aim once arrange is done, whether or not arrange
  moved anything.
- `post_arrange_halo` becomes a new field.
- `command_error` maps to `dispatch`'s `Err` (IC-02).
- `with_window_inventory_refresh` maps to `inventory_all` or `inventory`.
- Arrange passes map to `changes.arrange(space, Presentation::Force)`.
- **`broadcast_layout_changed` (IC-12)** maps to upstream's per-space
  `layout_changed`, published by `publish_space_changes` and
  `broadcast_layout_state_changed`. Every path that set the fork's flag must
  set it, and cli-contract's `events.json` must still see `layout_changed`.
  The last merge nearly lost this.

**Fork `Event` variants.**

| fork variant | merged form |
| --- | --- |
| `ArrangeAfterDisplayMoved` (DC-41), `DisplayHomingDeadline` | come back |
| `DisplayChurnBegin`/`End` | the spaces actor's revision and `TopologyInvalidated(u64)` |
| the four `Mouse*` drag variants | upstream's drag events, see (a) |
| `RegisterWmSender` | `RegisterSenders` |
| `SessionDidResignActive`, `SystemWillSleep` | upstream moved lock and sleep into the spaces actor (`af1eb9f7`): re-check DC-51's lock-screen hold there |
| `SpaceCreated`/`Destroyed` | the spaces actor (`4ae023ea`) |
| `WindowServerVisibilityChanged` | `WindowServerHidden`/`Unhidden` (WL-07) |

**The last merge's silent losses, to check by reading the resolution:**

- IC-12, the broadcast flag;
- TR-03, the `serde(skip)`s;
- FO-17's guard;
- LE-13's cycle;
- BR-08, no `cfg(test)` splits;
- DR-24, the mask.

**Gates:** focus-warps, admission-rules, window-lifecycle, space-workspace,
cli-contract (execute, events), and trace-golden.

## Per-file entries

Each entry gives the hunk count, what upstream did since `c345d6a`, what the
fork did there (with its catalogue ids), and the resolution. The
`SP/per-file` listings that produced these are reproducible:

- `git log --format='%h %s' c345d6a..upstream/main -- <path>`;
- the same over `c345d6a..main`;
- the catalogue ids, by matching fork hashes to each entry's "Fixed:" line.

### Build, workflows, top level

**`.github/workflows/release.yml`** — 6 hunks. **KEEP OURS.**

- **Upstream:**
  - parallel per-arch builds (`96dd46dc`);
  - per-arch lipo verify and manual reruns (`22a69793`);
  - `macos-latest` (`e2d6f316`);
  - the "stable codesign identity" (`c4551653`: imports a certificate and
    signs with `--identifier git.acsandmann.rift` and
    `git.acsandmann.rift.cli`);
  - a `Rift.app` bundle (`92e086d3`).
- **Fork:** the `MACOS_SIGNING` contract (adhoc/signed/notarized), the tag,
  version and CHANGELOG checks, notes from CHANGELOG, macos-26, the tap asset
  (BR-03, BR-04, BR-06).
- **Resolution.**
  - Decline `c4551653`, `92e086d3` and `e2d6f316`; the identifier would
    change the designated requirement and void every user's Accessibility
    grant.
  - Consider `22a69793`'s lipo check and `96dd46dc`'s parallelism as later
    fork commits.
  - Watch for a second `ref:` key (BR-06).
  - Pin the toolchain to 1.100.0.
  - Gate: build-release `workflows` and its decision table.

**`.github/workflows/docs.yml`** — DU. **KEEP OURS** (stays deleted).

- Upstream bumped it once.
- The fork declined it in `b5040d59`: it dispatches to `acsandmann/rift-docs`
  and fails on every push (BR-06).

**`.github/workflows/rust.yml`** — DU. **KEEP OURS** (stays deleted).

- **Upstream:** `89c907f2` and `d9fce409` keep AppKit and UI tests out of CI
  (`cargo nextest run -E 'not binary(settings_native)'`); `e2d6f316`
  macos-latest; its fmt job runs `cargo +nightly fmt --all --check`.
- **Fork:** `82b4ba6d` replaced it with `test.yml`.
- **Resolution.** Nothing to port, because `settings_native` skips itself
  under plain `cargo test`. Never take its `fmt --all` job.

**`Cargo.toml`** — 3 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:**
  - version 0.8.6;
  - the workspace adds `crates/rift-config-derive` and `exclude = ["cgs"]`;
  - dependencies: `cgs` 0.5.3, `multitouch`, `toml_edit`, optional
    `tracing-timing` behind a `timing` feature; `arc-swap`,
    `notify-debouncer-mini` and the ScreenCaptureKit, CoreMedia and IOSurface
    crates dropped;
  - AppKit features trimmed;
  - dev-profile changes, and `[[test]] settings_native`.
- **Fork:** version `-plus.n`, and the AppKit features `NSAccessibility`,
  `NSColorSpace`, `NSAnimationContext`, `NSGlassEffectView`, plus `NSPanel`
  and `NSStringDrawing` kept (BR-01, UI-01, UI-06).
- **Resolution.** Theirs, plus the fork features, plus `version =
  "0.8.6-plus.1"`. While here, settle BR-09: build-release found
  `[profile.release] strip = true`, so releases ship stripped against what
  CHANGELOG and BR-09 say.

**`Cargo.lock`** — 1 hunk. **TAKE THEIRS.** Regenerate with one plain `cargo
+1.100.0 check`, and confirm `rift-wm` reads `0.8.6-plus.1` (CI checks it).

**`README.md`** — 1 hunk. **KEEP OURS.** Upstream's README changes are
branding and links (`f14a1198` and others). The fork's README is the lean one
AGENTS.md asks for, with the `brew install performave/tap/rift-plus` line
(build-release `hygiene`).

**`rift.default.toml`** — 1 hunk. **KEEP OURS**, applying upstream's
additions.

- **Upstream:** documents binding modes, `[settings.drag_drop]`, shared
  workspaces, the overview, stack-line colours, and `mode = "per_display"`
  commented.
- **Fork:** documents every fork key (FO-07, IC-01, SA-01, DC-*, UI-06, …).
- **Resolution:**
  - document `virtual_workspaces.mode = "per_display"` as the default;
  - move `[settings.mouse]` docs to wherever (d) lands them;
  - remove `[settings.window_snapping]`;
  - fix the uncommented-example collisions config-compat found (finding 4);
  - gate: config-compat's `default/` fixtures.

### Protocol, client, binaries

**`crates/rift-protocol/src/commands.rs`** — 4 hunks. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** `CommandCatalog` derive, `CommandArgument`, `#[command(...)]`
  on every variant (`89387232`); `Balance` (`e536f3c5`); `MoveStackTab`
  (`0dd5fcaf`); `SwitchPresetColumnWidth`; `BindingMode`, `OpenSettings`.
- **Fork:** `Rotate`, `Mirror`, `ToggleWorkspaceLayout`, `DestroyWorkspace`;
  `SwitchToSpace`, `MoveWindowToSpace`, `CreateSpace`, `DestroySpace`,
  `RestoreDepartureLayout`, `AutosaveLayout`, `RecordTrace`, `DumpTrace`
  (LE-12, LE-14, SP-07–SP-14, TR-01, TR-05, PE-01, DC-53).
- **Resolution:** re-add each with a `#[command]` attribute, as in (d).

**`crates/rift-protocol/src/lib.rs`** — 1 hunk. **KEEP OURS.** A union of
re-exports: the fork's `MirrorAxis`, `RotateDegrees`, plus upstream's new
ones.

**`crates/rift-protocol/src/queries.rs`** — 1 hunk. **KEEP OURS.** A union of
the fork's `is_tiled`, `space_ids` and minimum size (IC-08, IC-09) with
upstream's `externally_managed`, `display_uuid`, `is_focused`,
`backing_scale`, `is_visible_space` and so on. All are `#[serde(default)]`.

**`crates/rift-client/src/lib.rs`** — 1 hunk. **TAKE THEIRS + RE-PORT.**

- **Upstream:** the claims API (`5556371f`), settings, binding modes, the
  faster client (`6c87b868`).
- **Fork:** `DEFAULT_SERVICE_NAME = "com.performave.rift-plus"` with the
  legacy fallback (IC-04, `0fbca152`).
- **Resolution:** re-apply the service name and `service_names()`.

**`src/bin/rift-cli.rs`** — 3 hunks. **KEEP OURS.**

- **Upstream:** its whole CLI lives here, and it added settings, binding mode,
  balance, preset column width, `--scope displays` and `validate_file`.
- **Fork:** the 68-line deprecated shim over `src/cli.rs` (IC-01).
- **Resolution:** port upstream's additions into `src/cli.rs`, as in (e).

**`src/bin/rift.rs`** — 4 hunks. **KEEP OURS**, applying upstream's startup
changes by hand.

- **Upstream:**
  - `run_on_start` only after ready (`ae900cd1`);
  - the settings process over Mach (`b2ded637`);
  - parked-window recovery on exit (`accfbc7d`, with `sys/window_recovery.rs`);
  - the new actors (gesture, drag preview, overview);
  - the `timing` feature, `--validate` through `validate_file`, and
    `load_for_startup_restore`.
- **Fork:**
  - the client tree in `rift` (IC-01), `sa`, `status`;
  - the osax supervisor (SA-08), the stale-sudoers warning (SA-10);
  - layout saves on SIGTERM and autosave (`lifecycle.rs`, PE-01);
  - the flight recorder (TR-01);
  - unknown-key reporting at start (IC-05).
- **Resolution:** keep both startup sequences, in the order given in (h)
  step 6.

**`src/sys/service.rs`** — 3 hunks. **KEEP OURS.**

- **Upstream:** `92e086d3` installs and launches a `Rift.app` bundle.
- **Fork:** the `com.performave.rift-plus` launchd label, the plist for the
  binary actually run, and detection of a second loaded job (IC-03, IC-04;
  `0fbca152`, `bd639f63`, `f29793e2`).
- **Resolution:** decline the `.app` bundling (lead decision; it changes the
  formula and the TCC identity).

### Config

**`src/common/config.rs`** — UD. **RE-HOME** into `src/common/config/types.rs`
(git sees it as a 44% rename) and `parse.rs`.

- **Upstream:** split the file in `b391d560` and `b2ded637`, with the derive
  crate.
- **Fork:** 25 commits: every fork key, `Easing`, the unknown-key repair
  (IC-05 `b3fb178`), matcher sharing (IC-06), the `edge_grab_px` default
  (DR-23), PE-05, SA-07, UI-05.
- **Resolution:** see (d). Six fork config tests go to `config/tests.rs`.

**`src/actor/config.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** rewritten for the settings source and revision-checked
  snapshots (`b7e7f452`), +580/−216.
- **Fork:** "Updated…" and "rejected, nothing applied" logging around
  validation (IC-06, IC-11).
- **Resolution:** re-add the two log lines.

**`src/model/app_rules.rs`** — 4 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** matching by SLS window tags (`b273aed9`), shared matchers
  (`7b8db22d`), `manage = true` for `AXDialog` (`165e29a5`, WL-03).
- **Fork:** `only_first_window` with `app_has_tiled_window` (WL-06,
  `1f4b4a54`).
- **Resolution:** re-add `only_first_window` and its context field.

### Input and drag

**`src/actor/input.rs`** — 21 hunks. **TAKE THEIRS + RE-PORT**, as in (a).
The worktree file interleaves both `on_event` bodies; do not resolve it hunk
by hunk.

**`src/sys/event.rs`** — 2 hunks. **KEEP OURS**, as in (a) step 1.

**`src/sys/gesture.rs`** — 3 hunks. **TAKE THEIRS.** The fork's change is
formatting only. Upstream moved touch decoding to `multitouch` and
`actor/gesture.rs` (`95cd9bad`).

**`src/sys/hotkey.rs`** — 1 hunk. **TAKE THEIRS.**

- **Upstream:** `Hotkey::overlaps`, `families()`, the keyboard-layout crash
  fix (`9fe25c70`).
- **Fork:** IN-01's round trip is already on both sides; its own delta here
  is formatting and comments.

**`src/sys/haptics.rs`** — 1 hunk. **TAKE THEIRS.** Formatting only; upstream
rebuilt it on `multitouch::Actuator`.

**`src/model/hidden_window_placement.rs`** — 1 hunk. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** a cheap sliver test (`17c3b7f5`), and parking scrolling
  windows 1 px on screen (`2c43f528`).
- **Fork:** a window visible on another display is not hidden (`1c02aee7`,
  DR-10, DR-11).
- **Resolution:** `corner_match || (sliver(screen) &&
  other_screens.all(sliver))`, plus a straddling-float test.

**`src/actor/reactor/events/drag.rs`** — 3 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** `build_drag_scene`, `cancel_drag`, `finish_drag` over
  `DragActor` (`dd4f3d99`), the drop haptic (`e8d5811b`),
  `apply_window_drop` and `relocate_window_with_drop` (`eb14120b`).
- **Fork:** DR-04, DR-06–DR-08, DR-10, DR-12, UI-02 (`0e9edc46`, `5f55d07a`,
  `3646b882`, `bc573868`, `1c02aee7`).
- **Resolution:** into `finish_drag`, as in (a) step 4.

**`src/actor/drag_swap.rs`** — UD. **RE-HOME** into `src/actor/drag.rs`.

- **Upstream:** deleted it in `dd4f3d99`.
- **Fork:** zone geometry, the cross-display edge split, the overlap scorer
  (`0e9edc46`, `a6c1d10a`, `bc573868`; DR-01, DR-02, DR-06).
- **Resolution:**
  - `drop_action` is the same as `classify_zone` + `resolve_action`;
  - `edge_direction` becomes `classify_edge`;
  - the scorer dies with `drag_swap_fraction`;
  - its two fork tests move;
  - remove `pub mod drag_swap`.

### Displays, spaces, workspaces

**`src/actor/spaces.rs`** — 12 hunks. **TAKE THEIRS + RE-PORT**, as in (b)
step 2.

- **Upstream:** owns topology through `NativeSnapshot`, `TopologyGuard`
  revisions and stable-sample acceptance; removed `ScreenParametersChanged`,
  the `releases_*_quarantine` flags and the `display_churn` globals.
- **Fork:**
  - serde for traces (`17d5f41f`, TR-05);
  - the TR-04 acts;
  - one code path under test (`f82e80c3`, SP-15, BR-08);
  - the remap guards (`07607afc`, `9053fdd3`, `27131d1f`, `b1aa66b1`;
    SP-03–SP-05);
  - the `display_churn` feed (`8851663a`).
- **Resolution:**
  - SP-03–SP-05 are covered by upstream's identity rules, so port their tests
    only;
  - DC-58 (`05fbe10d`'s edge gate) is superseded by revisions;
  - **unverified:** whether a screenshot overlay still costs a full inventory
    refresh, because `finalize_space_change` sets `inventory_all` on
    membership changes. Measure with `05fbe10d`'s repro.

**`src/actor/spaces/tests.rs`** — 3 hunks. **TAKE THEIRS + RE-PORT.** Port the
seven fork tests onto upstream's `Rig`; they use the removed
`ScreenParametersChanged`. Add tests for `display_space_order`,
`SpaceMadeByRift` and the ambiguity wedge.

**`src/model/virtual_workspace.rs`** — 16 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:**
  - one ordered catalog with `SpaceActivation`;
  - per-mode `namespace`, `scope_ids` and `effective_mode` (`ab131085`);
  - `transfer_workspace`, `plan_display_balance` and home pins;
  - seeding (`b2f93252`) and #691 (`48f5bbe0`, `9bbe8fe0`);
  - layout state inside the workspace (`671ab23f`);
  - ordinal rehoming on remap, which is the fork's SP-02, now upstream.
- **Fork:**
  - `936ec54b` (SP-01, SP-02), `60c69ba2` (PE-03);
  - `bdd5c7fe`, `e2a3db2e` (DC-24), `d7e9618a` (PE-04);
  - `63998469` (FO-05), `0cbb91c6` (FO-07), `738215a9` (IC-07);
  - `e8468072` (SP-14).
- **Resolution, onto `order` and `SpaceActivation`:**
  - `take_workspaces_of`, which drops ids from `order`, activation and home
    pins but keeps the slotmap entries (never use `remove_space` on a desktop
    rift destroys);
  - `drop_unindexed_workspaces`;
  - `workspace_absorbing` and `remove_workspace` (SP-14);
  - the focus history (FO-05);
  - reading `preserve_focus_per_workspace`, which upstream never reads
    (FO-07);
  - IC-07's test.
  - Drop the fork's `remap_space` and `WorkspaceLayouts`.

**`src/actor/reactor/events/space.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** the handlers dissolved into `analyze_space_snapshot`,
  `merge_space_deltas` and `reconcile_native_departure`/`_appearance`,
  deciding in `WindowStore::observe_native_departure`.
- **Fork:** DC-46 (`8bef43db`), FS-03 `still_known` (`2c3ed7fc`).
- **Resolution:**
  - DC-46: in `observe_native_departure`, `resolved == Some(reported) &&
    ordered_in == Some(true)` returns a new `NativeDeparture::Ignored`. Today
    it falls through to `Hidden`, which is the DC-46 bug.
  - FS-03: pin upstream's existing check with the fork's tests.

**`src/model/space_activation.rs`** — 2 hunks. **TAKE THEIRS.**

- Upstream replaced the per-screen transfer with `on_space_remapped`
  (`4309b11b`).
- Move the fork's two SP-11 INFO lines (`b318ba9e`) into it.
- Every remap the record makes must then call it ((b) step 4).

**`src/sys/screen.rs`** — 4 hunks. **KEEP OURS.**

- **Upstream:** cgs 0.4.0 call sites (`9a3c6785`), no-window-server test hooks
  (`cda9a6e1`), `set_active_menu_bar_display_uuid` (`088fe444`),
  `backing_scale`/`is_builtin` on `ScreenInfo`.
- **Fork:**
  - BR-07 overrides (`b23a9c14`, `358fb2d5`), `f82e80c3`;
  - `managed_display_spaces_in_order` (SP-07), `display_frame_for_uuid`;
  - DC-41 (`ce242388`);
  - the external-dock reservation and `active_display_bounds` (`164aef98`,
    LE-18).
- **Resolution:**
  - keep both sets of test hooks;
  - `SLSMainConnectionID()` becomes `main_connection()`;
  - the fork's `ScreenInfo` literals gain the two fields.
  - A dock-reservation change alters `ScreenInfo.frame`, which upstream reads
    as a physical change, so each costs a churn quarantine. Check with
    screen-geometry-docks.

**`src/actor/wm_controller.rs`** — 4 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** `AppDiscoverySource` on `AppLaunch` (`a88a35fe`),
  `retry_unattached_app`, `EnableHotkeys`, the command-catalog attributes.
- **Fork:** WL-11 adoption (`3c2144c3`, `89552b91`), external-dock plumbing
  (`164aef98`), `DestroyWorkspace` (`e8468072`, SP-14).
- **Resolution:**
  - fold `adopt_if_unknown` into `retry_unattached_app`, keeping the fork's
    ordering (before the activation is forwarded) and `AdoptApp`;
  - keep the external_dock sends;
  - `DestroyWorkspace` gets a `#[command]` attribute.

**`src/sys/display_churn.rs`** — UD. **RE-HOME** as a slim fork module.

- **Upstream:** deleted it in `b02bb337`; churn state lives in the spaces
  actor.
- **Fork:** `since_windows_last_moved` (`8851663a`: DC-14, DC-20, DC-29,
  DC-39), `since_display_change` (`8fd06342`, DC-42).
- **Resolution:**
  - keep `is_active()`, `LAST_ENDED` and both clocks, plus their test;
  - drop `begin`, `end`, `epoch` and `flags`;
  - feed it from the spaces actor as in (b) step 2;
  - re-add `pub mod display_churn` to `src/sys.rs`.

### Window lifecycle, identity, admission

**`src/actor/reactor/events/window.rs`** — 5 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** shrank to 188 lines; the logic moved to `window_lifecycle.rs`
  (#702), plus `0677b05b`, `5962d021`, `a91b36c8`, `6e9d9a9a`, `d23f5aa4`.
- **Fork:**
  - DC-43, a size report with no drag after a display change is an echo
    (`64e92f89`);
  - DC-44, relocations before a plug (`068da055`, `d15c8f99`, `91df77a0`,
    `4851a768`);
  - FS-13, self-fullscreen (`7d49cb0e`, `96055784`);
  - DR-04 (`9e4cad2e`);
  - the refusal acts (`e64f5c3d`, TR-04);
  - float handling (`15a4651b`);
  - the minimise slot restore, which is to be **deleted** under (c).
- **Resolution:** these go into `window_lifecycle.rs` and the frame-change
  path.

**`src/actor/reactor/native_tabs.rs`** — AA, 1 hunk. **TAKE THEIRS +
RE-PORT.** Both sides added a file of this name.

- **Upstream** (`659eaa56`, #560): `replace_native_tab` needs AX tab evidence
  and one outgoing predecessor. `retain_native_tab_slot_on_departure` holds
  the old slot until the AX inventory identifies the new tab. It is built on
  participation.
- **Fork** (`9e09133`, WL-09): window-server ordering alone (same pid, same
  desktop, same frame, within a moment), with the engine's
  `hand_off_native_tab` and `place_native_tab`.
- **Resolution:**
  - take upstream's;
  - port the fork's seven `native_tabs` tests;
  - add the fork's window-server heuristic as a fallback only for cases the
    tests show upstream missing, such as apps without AX tab evidence.
  - This is a lead decision. Gate: window-lifecycle.

**`src/actor/reactor/events/window_discovery.rs`** — 2 hunks. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** 549 → 129 lines, moved to `window_lifecycle.rs`.
- **Fork:**
  - PE-07, saved windows of a windowless app let go (`265b74a0`);
  - WL-04, a modal no longer retires the window it covers (`c67b9fda`);
  - WL-08, retire a destroyed window left ordered out (`a677aaf9`);
  - ghosts (`164aef98`).
- **Resolution:** into upstream's admission and membership functions.

**`src/actor/reactor/main_window.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**
Re-add `global_frontmost()` (WL-11) and the `#[cfg(test)]
register_app_for_test`.

**`src/model/window_store.rs`** — 12 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** +1,381 lines: `WindowRecord`, claims, native departures,
  fullscreen records, suspension.
- **Fork:**
  - `user_floating`, `set_user_floating` and `restore_user_floating` (WL-05,
    `0f3dfbe3`);
  - `frame_needs_reasserting` and `frame_reasserted` (FS-10, `3c938e7b`).
- **Resolution:** add both to `WindowRecord`.

**`src/model/tx_store.rs`** — 4 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** animation transaction ids (`d0bf93ff`, `6f78ad36`).
- **Fork:** `target_age` and `backdate_target` (LE-08, LE-10; `a3bc59c7`,
  `3646b882`).
- **Resolution:** re-add both. The 1.5 s rule (LE-10) reads them.

**`src/actor/app.rs`** — 9 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** +1,494 lines: frame-write and enhanced-UI changes
  (`51dca01c`, `5bd25641`, `46edf9a3`, `ba80b9d9`, `572b9425`), Java windows
  (`6bb3b7ce`), ignoring AX windows without an id (`e21dae08`), claims.
- **Fork:**
  - LE-09, drop a superseded frame write (`d45b8529`, `write_superseded`);
  - WL-07, untile an ordered-out and gone window (`0fc4e01a`);
  - WL-14, a late destroy for a superseded element (`130d6f7d`,
    `is_current_window_element`);
  - DR-11, notification silence while dragged (`1c02aee7`);
  - `read_main_window`.
- **Resolution:** port each into upstream's request handlers.

**`src/actor/window_notify.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** one thread (`483b20f2`), `WindowServerHidden` (`3bf1cde1`).
- **Fork:** FO-16 `attribute_focus_space` (`9c3f0b1d`), and the WL-07
  ordered-out notices, which now map onto `WindowServerHidden`/`Unhidden`.

**`src/sys/axuielement.rs`** — 1 hunk. **KEEP OURS.**

- **Fork:** FO-11 `dock_application_tile_at` (`100bdd06`),
  `set_messaging_timeout` (`3646b882`), the BR-07 test override
  (`358fb2d5`), external-dock AX (`164aef98`).
- **Resolution:** apply upstream's cgs 0.4.0 and Java-window hunks.

### Reactor core

**`src/actor/reactor.rs`** — 56 hunks. **TAKE THEIRS + RE-PORT**, as in
[reactor core](#the-reactor-core-700-702).

- **Fork:** 119 commits, and 78 functions with no upstream counterpart,
  carrying most DC, DR, FO, SP and WL ids.
- **Resolution:** port into fork-owned submodules.

**`src/actor/reactor/tests.rs`** — 10 hunks. **TAKE THEIRS + RE-PORT.**

- Upstream has 288 tests here, the fork 401, the base 166.
- Port the fork's tests by group, as in (f). Under a take-theirs resolution
  this file alone loses 203.

**`src/actor/reactor/events/outcome.rs`** — UD. **RE-HOME** into
`reactor/changes.rs` (`7d0e5e3b`).

- **Fork:** `post_arrange_focus_warp` (FO-09, `270e069b`), `post_arrange_halo`
  (UI-06), `broadcast_layout_changed` (IC-12, `a7b54698`), `command_error`
  (IC-02, `885c4155`, `b318ba9e`), `with_window_inventory_refresh`.
- **Resolution:** the mapping in [reactor core](#the-reactor-core-700-702).

**`src/actor/reactor/events/command.rs`** — 3 hunks. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** rewritten (+347/−507: `113214f6`, `30e812a7`, `f4feb458`,
  `79c1b7b0`, #700, #702).
- **Fork:**
  - FO-13, `focus_display` across a native-fullscreen app (`b0fd1818`,
    `84d9030e`, `23dcc79b`);
  - FO-08, focus handed back (`07b20a4c`);
  - IC-02 (`b318ba9e`, `885c4155`);
  - `handle_command_reactor_autosave_layout` (`2c3ed7fc`);
  - the halo request (`e7ac0ab7`);
  - toggle-layout (`75b00800`) and yabai parity (`e8468072`).

**`src/actor/reactor/animation.rs`** — 4 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** Core Animation, txids, scrolling animations, and pausing
  display links (`d0bf93ff`, `6f78ad36`, `f4059680`, `95728f71`, `0384b456`,
  `17a3c021`).
- **Fork:**
  - one resize write in flight and never coalescing the last (`e3514079`,
    `7445cc01`, DR-21);
  - resending an unanswered write (`a3bc59c7`, `1abdf491`, LE-08);
  - DC-42's live-frame check (`460bd4ee`, `8fd06342`);
  - FS-10 (`3c938e7b`);
  - the trace acts (`17d5f41f`).

**`src/actor/reactor/managers.rs`** — 6 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** `LayoutManager::commit`, `DragManager`.
- **Fork:**
  - the ghost rule at every arrange (`a8d5a9ca`, WL-10);
  - held arranges for moved displays (`5baa12bb`, `9c5d200d`, `ce242388`;
    DC-41);
  - `arrange_pending` (`02e7e65d`, DC-28), handed-over desktops (`4080961f`,
    DC-27), `spaces_to_arrange` (LE-16);
  - resize bases and minimums (`476942aa`, `162c778d`, `d5b6117e`,
    `e754a999`);
  - the halo, and the seam-finish watch (`34e4fe2e`).

**`src/actor/reactor/query.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** the snapshot, claims, binding mode, and windows sorted by
  layout (`3ef20d43`).
- **Fork:** re-add `space_ids` (IC-08, `e32bff79`), the version in status
  (IC-03, `fc270afd`), and command errors (`885c4155`).

**`src/actor/reactor/utils.rs`** — 1 hunk. **TAKE THEIRS + RE-PORT.** WL-02
(`3646b882`): re-judge a rejected window against a freshly queried layer,
inside upstream's centralised admission (#702).

**`src/actor/reactor/testing.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**
Re-add the fork's `is_standard: is_manageable`, and the
`VerifyWindowAlive`/`SetDragNotificationSilence` request arms.

**`src/model/reactor.rs`** — 1 hunk. **TAKE THEIRS + RE-PORT.** Re-add
`Serialize`/`Deserialize` and `CGRectDef` on the types traces carry (TR-05).

**`src/model/server.rs`** — 9 hunks. **KEEP OURS**, as a union.

- **Fork:** `space_ids` (IC-08), `is_tiled` (IC-09), minimum size
  (`8339813`), fullscreen exit (`3c938e7b`).
- **Upstream:** claims, display fields, `is_focused`.
- **Resolution:** both are additive, so keep all fields.

**`src/actor/reactor/replay.rs`** — 1 hunk. **KEEP OURS**, plus upstream's
`serialize_to_string(&Default::default())`. See (g).

### Layout engine and persistence

**`src/layout_engine/engine.rs`** — 65 hunks. **TAKE THEIRS + RE-PORT**, as
in [the layout engine](#the-layout-engine-pr-688).

- **Fork:** 51 commits. The functions to carry are `insert_window_next_to`,
  `cluster_windows_after_selection`, `windows_on_space_in_layout_order`,
  `adopt_layout_modes_on_space`, `observed_min_size` and friends,
  `focus_with`, `follow_floating_position`, `forget_space`,
  `hand_off_native_tab`, `restore_slot` (dies with (c)), `tree_digest` and
  others, plus 11 fork tests at risk.

**`src/layout_engine/systems.rs`** — 2 hunks. **TAKE THEIRS + RE-PORT.**

- **Fork trait additions:** `rotate`, `mirror`, `insert_window_next_to`,
  `can_insert_next_to`, `restore_slot`, `slot_of`, `windows_share_a_stack`.
- **Their new homes:**
  - `LayoutEdit::Rotate` and `LayoutEdit::Mirror`;
  - `WindowDropAction::Insert`;
  - `WindowQuery::Stack`;
  - participation, which replaces `restore_slot` and `slot_of`.

**`src/layout_engine/systems/bsp.rs`** — 17 hunks. **TAKE THEIRS + RE-PORT.**

- **Upstream:** +1,674/−1,436 (#489, #581, #615, #611, PR 688, `0677b05b`).
- **Fork:** +1,317 lines and 18 tests: rotate and mirror, insert-next-to,
  `move_edge_to`, weighted balance, leaf retirement, `copy_subtree`, and
  `keep_fullscreen`.
- **Resolution:** as in [the layout engine](#the-layout-engine-pr-688); 8
  fork tests are at risk.

**`src/layout_engine/systems/traditional.rs`** — 2 hunks. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** 5,523 → 953 lines; the code moved to `groups.rs` and
  `tiles.rs`, and most of its tests went.
- **Fork:** `rotate`, `mirror`, `windows_share_a_stack` (`e846807`).

**`src/layout_engine/systems/stack.rs`** — 1 hunk. **TAKE THEIRS.** The fork's
only addition, `windows_share_a_stack`, becomes `WindowQuery::Stack`.

**`src/layout_engine/systems/scrolling.rs`** — 7 hunks. **TAKE THEIRS.** The
fork's change is formatting only, and upstream's is the one to take
(`2a73a800`, `2c43f528`).

**`src/model/tree.rs`** (7 hunks) and **`src/model/selection.rs`** (3 hunks).
**TAKE THEIRS.** Formatting only on the fork side.

**`src/layout_engine/workspaces.rs`** — 3 hunks. **TAKE THEIRS.**

- **Upstream:** 306 → 115 lines: one tree per workspace.
- **Fork:** per-size and space-keyed helpers (`same_shape` LE-03,
  `remove_workspaces` DC-24, `has_state` PE-02); TR-04 acts.
- **Resolution:** all moot or moved to `virtual_workspace.rs`. Retire LE-03's
  tests with that reason.

**`src/layout_engine/engine/persistence/{mod,restore,snapshot,storage}.rs`**
— 1, 5, 3 and 5 hunks. **TAKE THEIRS + RE-PORT**, as in (i).

- **The fork's `storage.rs`:** `deserialize_snapshot_from_str`,
  `loadable_snapshot`, `prepare_persisted_state`, `snapshot_age`,
  `snapshot_current_layout[_lightly]`, `migrate_workspace_layout_keys`.
- **The fork's `restore.rs`:** `restore_from_snapshot`,
  `restore_layout_from_snapshot`, `restore_saved_layout`.
- **The fork's `snapshot.rs`:** `prune_detached_workspaces`,
  `prune_spaces_without_layout_state`, and the fork schema-3 reader.

**`src/layout_engine/engine/persistence/tests.rs`** — 6 hunks. **TAKE THEIRS
+ RE-PORT.** Upstream went 2,315 → 430 lines. Port the fork's six tests,
retargeted as in (i).

**`src/layout_engine/engine/persistence/reconcile.rs`** — UD. **RE-HOME** into
`restore.rs`.

- Upstream deleted it in `79c1b7b0`.
- The fork's two pieces:
  - the workspace re-keying (`936ec54b`), which is moot;
  - restored windows getting the standing of a manual choice through
    `set_user_floating` (`2c3ed7fc`, WL-05, PE-01), which moves.

**`src/model/floating_position_store.rs`** — 1 hunk. **TAKE THEIRS +
RE-PORT.**

- **Upstream:** the schema-4 store (`79c1b7b0`).
- **Fork:** `forget_space` and `remove_workspaces` (DC-24, PE-04), and the
  key shape that PE-08 converts.

### sys and UI odds and ends

**`src/sys/window_server.rs`** — 6 hunks. **KEEP OURS.**

- **Upstream's hunks to apply:**
  - its test overrides (`TEST_CURSOR_LOCATION_OVERRIDE`,
    `TEST_WINDOW_SPACE_QUERY_COUNT`) beside the fork's;
  - `window_tags` and `window_parent` (`b273aed9`, `ecdee64e`);
  - `get_window_with_transient`, wrapped in the fork's `trace::observe`;
  - `main_connection()`.
- **Fork's side kept:** the `live_answer` seam (BR-07), `onscreen_raised_windows`
  (LE-18), focus resolution (FO-14, FO-16), the order-in read (FS-04), and
  the trace wrappers.

**`src/sys.rs`**, **`src/actor.rs`**, **`src/ui.rs`** — 1 hunk each. **KEEP
OURS.** Union the module lists, as in the ground rules.

**`src/common/log.rs`** — 1 hunk. **TAKE THEIRS + RE-PORT.** Upstream gated
timing behind a feature (`f7c58453`). Re-apply the fork's default filter
`rift_wm=info,info` (TR-07). Note that `show-timing` prints nothing unless
built with `--features timing`.

**`src/ui/stack_line.rs`** — UD. **TAKE THEIRS**, accepting the deletion. The
fork's change is formatting only; upstream's `952fc178` moved the stack line
onto cgs. Re-home only `Color` into `ui/common.rs` for the drop overlay and
tile halo.

**`src/sys/cgs_window.rs`** — UD. **TAKE THEIRS**, accepting the deletion. The
fork's change is formatting only; see (j).

**`src/ui/common.rs`**, **`src/ui/menu_bar.rs`** (3 hunks),
**`src/ui/mission_control.rs`**, **`src/actor/mission_control.rs`**,
**`src/actor/stack_line.rs`**, **`src/sys/dispatch.rs`**,
**`src/sys/display_link.rs`** (2 hunks), **`src/sys/executor.rs`** — 1 hunk
each unless stated. **TAKE THEIRS.** The fork's change in every one is
formatting only. The overview, menu bar and stack line arrive whole; whether
to ship or gate them is a lead decision.

## Fork-only files that merge cleanly but will not compile

**`display_record.rs`, `display_archive.rs`.** Upstream renamed or removed
these:

| fork symbol | merged equivalent |
| --- | --- |
| `EventOutcome` | `&mut Changes`: `with_layout_event(SpaceExposed)` → `expose_space_if_known`; inventory refresh → `inventory_all`; arrange passes → `changes.arrange(None, Presentation::Force)`. Mapping unverified. |
| `virtual_workspace_manager[_mut]()` | `workspaces[_mut]()` |
| `update_space_display(space, Option<String>)` | `Option<&str>`; it now also writes home pins and `display_last_space` |
| `remap_space_state` | the new `remap_native_space` |
| `snapshot_current_layout[_lightly]`, `restore_layout_from_snapshot` | wrappers over `snapshot_string` (now `pub(super)`) and `PersistedLayout::parse`; `RestoreRequest` lost `from_space` |
| `layout_modes_on_space`, `adopt_layout_modes_on_space`, `adopt_active_layout_for_all_sizes` | `layout_mode`, `replace_layout_mode`, `ensure_active` |
| `user_floating` family | none; re-add |
| `DragState::{Active, PendingSwap}` | `is_in_drag()` |
| `refresh_quarantine_manager.display_churn_active` | `display_churn::is_active()` |
| `space_state.last_user_space_by_display` | `last_space_for_display_uuid()` |
| `fail_command` | `dispatch`'s `Err` |
| `Event::DisplayHomingDeadline` | re-add |

Upstream also has no `windows_on_space_in_layout_order`,
`cluster_windows_after_selection`, `mark_window_floating`,
`departed_displays` or `workspace_info_for_window_any`: they are fork engine
functions to re-port.

**`desktop_match.rs`.** It uses only `WindowId`, the collections and
`SpaceId`, so it compiles once its `mod` line is back.

**`fullscreen_slots.rs`.** It uses `RestoreRequest`, `RestoreScope`,
`RestoreSource`, `Slot` and `remap_space`. There is no `Slot` upstream, and
`RestoreRequest` changed. Gate it in phase 1 and delete it under (c).

**`native_tabs.rs`** (the fork's version). It needs `Slot`,
`hand_off_native_tab`, `place_native_tab`, and `WindowStore::user_floating` /
`mark_window_hidden`. See its per-file entry.

**`tile_halo.rs`** (actor and UI) and **`drop_overlay.rs`** (actor and UI):

- `crate::ui::stack_line::Color` is gone; re-home it.
- `DispatchExt::after_f_s` now wants `T: Send + 'static` (probably satisfied;
  unverified).
- Their settings structs must be back in `UiSettings`.
- They need the `NSPanel`/`NSGlassEffectView` features.

**`external_dock.rs`** (actor and sys). `ScreenRefreshRequested`, `Observer`,
`Timer` and `menu_bar_height` are unchanged. `active_display_bounds` and
`onscreen_raised_windows` live in KEEP OURS files. Only
`layout.external_docks` has to move into `types.rs`.

**`src/cli.rs`.**

- `layout::LayoutEngine::load` becomes `validate_file`.
- `RestoreScope` gained `Displays`.
- The fork command variants must exist in the protocol.
- `crate::common::config::ConfigCommand` and `restore_file` resolve through
  `types::*`, though the `ConfigCommand` re-export is unverified.
- `common::log::MetricsCommand` is still re-exported.

**`src/status.rs`.** `ipc::RiftMachClient`, `sys::osax` and `sys::service`
are unchanged. It compiles.

**`src/sys/trace.rs`** and **`src/sys/lifecycle.rs`.** Self-contained.
`lifecycle.rs` takes a save closure, which `rift.rs` must point at
`save_current_layout`.

**`src/sys/scripting_addition.rs`**, **`osax.rs`**, **`osax_supervisor.rs`**,
**`src/osax/`**:

- only `config::SpaceSwitchAnimationSettings` moves, re-exported through
  `types::*`;
- `RiftMachClient`, `RiftRequest::ExecuteCommand`, `ReloadConfig` and
  `RiftResponse::Error` all exist upstream;
- `src/osax/` and `build.rs`'s osax build auto-merged; keep the
  `std::env::var("CARGO_MANIFEST_DIR")` fix (`51018359`);
- `OSAX_VERSION` must still agree with `common.h`;
- the loader and payload stay ad-hoc signed (SA-02, SA-03).

**`src/sys/space_switch.rs`.** Untouched upstream. Change
`SLSMainConnectionID` to `main_connection()` at its two call sites, and import
`SpaceSwitchMethod` from `types`.

## Silent conflicts in the auto-merged files

Each of these merged without a marker and is wrong or incomplete:

1. **`src/sys/event_tap.rs`: tail placement.** It is byte-identical to
   upstream, so `TailAppendEventTap` replaces the fork's head placement
   (IN-02). See (a).
2. **`src/sys.rs`: `display_churn` is gone.** The module line was dropped,
   which orphans the file's tests.
3. **`src/sys/skylight.rs`: 19 declarations gone,** including
   `SLSMainConnectionID`, which the fork's `screen.rs` and `space_switch.rs`
   still call.
4. **`assets/Info.plist`.**
   - It keeps the fork's `com.performave.rift-plus`.
   - It gains upstream's `@VERSION@` `CFBundleVersion` and
     `CFBundleShortVersionString`, `LSUIElement`, and a screen-recording
     usage string.
   - The merged `build.rs` expands `@VERSION@` into `OUT_DIR`, and `rift.rs`
     embeds that copy.
   - Confirm the expansion uses the fork's `RIFT_VERSION` (`-plus.n+hash`)
     and that no unexpanded placeholder ships (build-release `binaries`).
5. **`.cargo/config.toml` (new):** `RUST_TEST_THREADS = "1"` for every `cargo
   test`, CI included.
6. **`tag.yml`.** It is identical on both sides, still live, and auto-tags any
   push that changes `Cargo.toml`. That is how the unasked-for
   `v0.5.10-plus.1` happened (build-release "what it already found").
7. **`src/layout_engine/systems/{master_stack,floating,constraints}.rs`, new
   `groups.rs` and `tiles.rs`:** upstream code with no fork changes, but the
   fork's re-ported operations land here (rotate, mirror, balance, minimum
   sizes).
8. **`src/model/drag.rs`, `src/actor/drag.rs`, `src/actor/gesture.rs`,
   `src/ui/drag_preview.rs`, `src/ui/settings/*`, `src/sys/window_recovery.rs`,
   `src/sys/installed_apps.rs`:** new upstream modules. The settings UI and
   the drag preview are features nobody in the fork has run.
9. **`src/actor/raise_manager.rs`, `menu_bar.rs` (actor),
   `notification_center.rs`, `src/ipc/*`:** upstream logic around fork call
   sites.
   - The fork's lock-screen hold reads `notification_center` (DC-51).
   - The `RIFT_*` environment of `subscribe cli` lives in `src/ipc/cli_exec.rs`
     (`aba4de89`).
   - Gate both with cli-contract and standby-lock.

## Unverified, to settle early

These were found by reading code, not by building or running it. Each one
could change a port's shape.

- **Cmd+H.** Do a hidden app's windows suspend under upstream's rules (keeping
  their slot), or are they removed? Settle it first with
  harness/fullscreen-slots on the merged build.
- **Stand-in desktops.** Do they wedge upstream's forwarder (two ambiguous
  replacements, so nothing is ever forwarded)? `SpaceMadeByRift` is designed
  against that from the code, and needs a VM case.
- **DC-58.** Does a screenshot overlay still cost a full inventory refresh
  under revision gating? Use `05fbe10d`'s repro.
- **The settings UI.** Does a save through `document.rs` leave the fork-only
  keys and comments in place? Needs a config-compat live case.
- **IC-12.** Does upstream's `layout_changed` reach subscribers on every path
  that set the fork's broadcast flag? Check cli-contract `events.json`.
- **`@VERSION@`.** Is it expanded with the fork's version string in the
  embedded plist? Check build-release `binaries`.
- **Compile details:** `DispatchExt::after_f_s`'s new `Send` bound for the
  overlays, and the `ConfigCommand` re-export through `types::*`.

## Decisions for the lead

1. **`virtual_workspaces.mode` default.** Pin `per_display` (move `#[default]` in `types.rs`, decline `643ee84f`), as the standing decision says, or keep upstream's `global` and first prove the display record under it.
2. **Workflows.** Delete `tag.yml`, which is live, identical upstream, and auto-tags any push touching `Cargo.toml`. Confirm that `docs.yml` and `rust.yml` stay deleted. List all three under Declined.
3. **`rift-cli`.** Keep the 68-line deprecated shim over `src/cli.rs` (IC-01), or drop the second binary at `0.8.6-plus.1` and update the formula.
4. **Upstream's settings UI** (a separate process that writes the config through `toml_edit`). Ship it, gate it off until a UI save is shown to keep the fork's keys, or decline it.
5. **Upstream's overview (Mission Control rewrite), stack-line tab bar and menu bar.** The fork's own changes there were formatting only. Take them as they are, or gate them until VM-checked.
6. **Identity.** Keep `com.performave.rift-plus` and the `MACOS_SIGNING` contract. Decline `c4551653` (`--identifier git.acsandmann.rift`) and `92e086d3` (the `Rift.app` bundle), either of which would change the designated requirement and cost every user their Accessibility grant.
7. **Input tap placement.** Head of the chain (IN-02, decline `80d54f0d`), tail as upstream has it (Hyper-key remappers), or a setting.
8. **Modifier drags.** Migrate `[settings.mouse]` into upstream's `[settings.drag_drop]` (adding Resize, `edge_resize`, `edge_grab_px`, `takeover_float_drags`) or keep the fork's table. Also: exact or superset modifier matching, and whether to keep upstream's default-on `fn`+move drag.
9. **Drop feedback.** The fork's glass overlay as the renderer, with upstream's CGS drag preview as the fallback, or only one of them.
10. **Persistence schema.** Write a new schema 6, so the fork's "3" and upstream's "3" are never confused again, or stay at 5 and recognise the fork's file by shape on every load.
11. **Toolchain.** Commit a `rust-toolchain.toml` pinning 1.100.0 (this changes every engineer's local `cargo` and `just`), or pin CI only and document `cargo +1.100.0`.
12. **`balance`.** The fork's window-weighted splits (LE-11) or upstream's per-axis evening (`e536f3c5`).
13. **`next_window`/`prev_window`.** The fork's stack-only cycle (LE-13, which regressed last merge) or upstream's cycle through every visible window.
14. **Ghost tiles under participation.** Suspend them, which keeps the slot (recommended), or untile them as today (WL-10).
15. **Native tabs.** Upstream's AX-evidence design alone, or with the fork's window-server heuristic as a fallback for apps it misses.
16. **Per-size trees.** Accept upstream's one tree per workspace, which retires LE-02/LE-03 and their tests, or re-port per-size trees.
17. **Test hygiene (BR-08).** Accept upstream's `RUST_TEST_THREADS=1` in `.cargo/config.toml`, and decide whether its re-added `cfg(test)` splits in `spaces.rs` are rewritten through `live_answer` or recorded as an exception.
18. **Upstream's eviction-ordinal and native-layout recovery** (`4309b11b`) while the display record is on. Disable it (recommended), or let both run.

## Decisions taken, 2026-11-22

Defaults set by the lead so the merge can start, each following a standing
decision or the fork's established position. Items marked *Eric* change what
users get and are his to overturn; the rest are engineering calls.

1. `virtual_workspaces.mode` defaults to `per_display`; `643ee84f` declined.
2. `tag.yml` deleted; `docs.yml` and `rust.yml` stay deleted. All three listed
   under Declined in the changelog. *Eric*
3. `rift-cli` stays as the deprecated shim. *Eric*
4. The settings UI is taken, built, and reachable, but its save path is gated
   off until the config-compat live check shows a UI save keeps every fork
   key in the developer's config. If that cannot be shown in this sync it
   ships hidden. *Eric*
5. Overview, stack-line tab bar and menu bar: taken as upstream has them,
   checked by the screen-geometry-docks and fullscreen-slots harnesses.
6. Identity: `com.performave.rift-plus` and the `MACOS_SIGNING` contract are
   kept; `c4551653` and `92e086d3` declined.
   *Later (Eric, 2026-12-16): the app bundle is taken after all, under
   `com.performave.rift-plus`; `c4551653` stays declined. See BR-10 in
   docs/regression-catalogue.md.*
7. Input tap at the head of the chain; `80d54f0d` declined, with the reason
   (a Hyper-key remapper user can ask for a setting) in the changelog.
8. `[settings.mouse]` keeps loading as the fork's table and maps onto the
   merged drag model; exact modifier matching as the fork has it; upstream's
   default-on `fn`+move drag off by default. *Eric*
9. Drop feedback: the fork's glass overlay renders, upstream's CGS drag
   preview is the fallback when the overlay cannot be shown.
10. Persistence: a new schema 6 for the merged format, with readers for the
    fork's schema 3 (recognised by shape) and upstream's 3 to 5, and a test
    fixture for each. Users' files load without a migration step.
11. Toolchain: no `rust-toolchain.toml`. `rust-version = "1.100"` in
    Cargo.toml so an old cargo fails with a clear message; CI already tracks
    stable, which is 1.100; `docs/development.md` says `rustup update`. *Eric*
12. `balance` keeps the fork's window-weighted splits (LE-11).
13. `next_window`/`prev_window` keep the fork's stack-only cycle (LE-13).
14. Ghost tiles under participation are suspended, keeping their slot.
15. Native tabs: upstream's AX-evidence design, with the fork's window-server
    heuristic kept as the fallback for apps it misses, behind one function so
    it can be removed when the evidence covers them.
16. One layout tree per workspace, as upstream has it. LE-02 and LE-03 and
    their tests retire with that reason in the test ledger; the
    display-churn matrix is the gate that the display archive still covers
    the laptop-versus-monitor case they existed for.
17. `RUST_TEST_THREADS=1` in `.cargo/config.toml` accepted; the `cfg(test)`
    splits in `spaces.rs` go through `live_answer` where that is a local
    change and are recorded as exceptions otherwise.
18. Upstream's eviction-ordinal and native-layout recovery (`4309b11b`) is
    disabled while the display record is on.
