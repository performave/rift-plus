# AGENTS.md

Guidance for AI agents and new contributors working in this repository.

## What this repo is

A fork of [acsandmann/rift](https://github.com/acsandmann/rift), a
tiling window manager for macOS. Rust; one binary (`rift`) plus a CLI
(`rift-cli`), distributed as CI-signed releases through
[performave/homebrew-tap](https://github.com/performave/homebrew-tap) as
`rift-plus`.

### Remotes

- `origin` → `performave/rift-plus` (this fork; push here)
- `upstream` → `acsandmann/rift` (pull new releases and tags from here)

```bash
git fetch upstream --tags
```

Taking upstream's work in is a **merge**, not a rebase — this fork is over four
hundred commits ahead (426 when it merged upstream v0.8.6), and rebasing would
replay every one of them onto a tree that has moved underneath.
**[docs/upstream-sync.md](docs/upstream-sync.md)** is the playbook: what a sync
costs, what is worth taking, what to decline, and the decisions that stand from
one sync to the next. [docs/upstream-sync-plan.md](docs/upstream-sync-plan.md)
and [docs/upstream-sync-log.md](docs/upstream-sync-log.md) are the record of
the v0.8.6 one.

## Conventions

- **[Conventional Commits](https://www.conventionalcommits.org/)** for every
  commit: `<type>(<scope>): <summary>`.
- **[Keep a Changelog](https://keepachangelog.com/en/1.1.0/)** in
  `CHANGELOG.md`. Add user-visible changes under `## [Unreleased]` as you make
  them, or, while `Cargo.toml` holds a version that is not tagged yet, under
  that version's `- Unreleased` section ([releasing.md](docs/releasing.md#a-version-waiting-to-be-tagged)).
  Entries describe this fork relative to *upstream*. The release notes are
  extracted from this file verbatim.
- **[Semantic Versioning](https://semver.org/spec/v2.0.0.html)**, with the fork
  suffix `<upstream>-plus.<n>` (e.g. `0.8.6-plus.1`). `Cargo.toml` is the source
  of truth; the tag is `v` + that string, and CI refuses to release when the
  tag, `Cargo.toml`, `Cargo.lock` and `CHANGELOG.md` disagree.
- **Documentation lives in [`docs/`](docs/).** Keep `README.md` lean — what rift
  is, how to install it, and links onward. Put anything longer in `docs/` and
  link to it.
- Match the surrounding code style. Comments explain *why*, in prose, at the
  density of the code around them.
- `just fmt` formats only the files you changed. **Never `cargo fmt --all`** —
  the tree inherited from upstream does not all satisfy current nightly
  rustfmt, and reformatting it wholesale makes every later upstream merge
  conflict on lines nobody changed. CI checks only the files this fork's own
  commits touched, for the same reason.

Full detail in [CONTRIBUTING.md](CONTRIBUTING.md).

## Local development

`just` lists every recipe; **[docs/development.md](docs/development.md)** is the
guide.

- `just dev` — the loop: fast build, swap the binaries Homebrew's service runs,
  re-sign, restart. ~20s.
- `just check` — what CI runs.

**Signing is not optional locally.** macOS records the Accessibility grant
against a binary's designated requirement, so an ad-hoc signature pins it to a
cdhash that every rebuild changes: rift then silently loses Accessibility and
respawns in a launchd loop. `just` signs with a real certificate (the
justfile's `identity`; a free account's Apple Development one is enough).

## Releases

Pushing a `v*` tag runs `.github/workflows/release.yml`, which builds universal,
wraps `rift` in `Rift.app` (`scripts/bundle-app.sh`, also what `just dev` and
the formula's `--HEAD` build use), signs it whole with the hardened runtime,
and opens a **draft** release with notes taken from `CHANGELOG.md`. Publishing
that draft fires `tap.yml`, which bumps the formula. rift ships as an app
because macOS keys an app's Accessibility grant on its bundle id and
signature, not on the per-version keg path a bare binary's grant follows; keep
the identifier `com.performave.rift-plus` (BR-10 in
[docs/regression-catalogue.md](docs/regression-catalogue.md)).

The `MACOS_SIGNING` repository variable picks the signature: `adhoc` (the
default, unset), `signed` (any certificate, no notarization), or `notarized`
(Developer ID). There is no paid Apple Developer account right now, so releases
are `signed` with the free account's Apple Development certificate. Do not make
signing depend on whether the Apple secrets are set: the old paid team's App
Store Connect secrets are still there, and its certificate is revoked.

- Cutting one: **[docs/releasing.md](docs/releasing.md)** (`just bump`, `just
  tag`, `just untag`)
- One-time secrets: **[docs/ci-setup.md](docs/ci-setup.md)**

## Architecture (orientation, not exhaustive)

- `src/bin/rift.rs` — entry point and actor wiring. With no subcommand it runs
  the window manager; the subcommands are one-shots that exit without starting
  it.
- `src/cli.rs` — the client command tree (`query`, `execute`, `subscribe`) and
  its dispatch. Both binaries parse and run it, so `rift query windows` and
  `rift-cli query windows` are the same code. `src/bin/rift-cli.rs` is a thin
  second entry point, deprecated and kept only so existing scripts and installs
  keep working — document `rift` everywhere.
- `src/actor/` — the actors: `reactor` is the core, with `app`, `spaces`,
  `drag`, `config`, `wm_controller` and friends around it. In the reactor,
  `changes.rs` collects what handling an event changed, for one layout pass at
  the end, and `window_lifecycle.rs` decides which windows are managed.
- `src/layout_engine/` — the layout systems (bsp, stack, scrolling,
  traditional, master-stack, floating) over the shared tree code in
  `systems/groups.rs` and `systems/tiles.rs`. One tree per workspace.
- `src/common/config/` — the config. `types.rs` is upstream's, derived with
  `crates/rift-config-derive` (`#[setting]`, which is also what the Settings
  window is generated from). This fork's own keys live in `fork.rs`, each
  `#[setting(ignore)]`, so a sync conflicts in the field lines and not in the
  types. `parse.rs` drops an unknown key with a warning rather than refusing
  the file.
- `src/ui/` — what rift draws: the menu bar, the overview
  (`mission_control.rs`), the Settings window (`settings/`, which runs as `rift
  --settings` in a process of its own), the drag preview, and this fork's drop
  overlay and tile halo. Upstream draws through the `cgs` crate, which replaced
  `src/sys/cgs_window.rs`.
- `src/model/` — window/space state that outlives a single event.
- `src/sys/` — the macOS edge: accessibility, SkyLight, events, screens.
- `crates/rift-protocol`, `crates/rift-client` — the IPC surface, for the CLI
  and for anything else that wants to drive rift.

Until the v0.8.6 sync's ports have all landed, fork code that does not build on
the merged tree yet sits behind the `pending-port` cargo feature, which is off
and is not meant to build when on; each port removes its own gates.
[docs/upstream-sync-log.md](docs/upstream-sync-log.md) lists what is behind
it.

### The scripting addition

The one subsystem with machine-wide side effects. `src/osax/` is vendored from
yabai (MIT — see `src/osax/LICENSE-yabai`) and compiled by `build.rs` into a
payload injected into `Dock.app`; `src/sys/osax.rs` installs and injects it, and
`src/sys/scripting_addition.rs` is the client.

Read **[docs/scripting-addition.md](docs/scripting-addition.md)** before
touching any of it. Constraints that are easy to break:

- It requires the user to partially disable SIP and set the
  `-arm64e_preview_abi` boot-arg. No code or signing change removes that.
- `OSAX_VERSION` is defined in both `src/osax/common.h` and `src/sys/osax.rs`; a
  test fails if they drift.
- **The injected loader and payload must only ever be ad-hoc signed.** They run
  inside Dock. Hardened-runtime signing the main `rift` binary is fine and is
  what release builds do — never extend it to those two.
- Keep `src/osax/` close to upstream yabai so their fixes stay easy to pull in.
