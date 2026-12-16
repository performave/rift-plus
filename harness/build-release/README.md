# build-release

Everything about building, signing, versioning and releasing this fork that
`cargo test` cannot see, recorded so that the upstream v0.8.6 merge — or any
change after it — has to say out loud what it moved. Host only: it runs
cargo, `codesign`, `lipo` and the built `rift --version` / `rift help`, and
never the VM, the Homebrew Cellar, the running service or `rift sa`.

None of this fails a test when it breaks. A workflow comes back from upstream
pointed at upstream's infrastructure and fails only once it is pushed. A
bundle identifier changes the designated requirement and every user loses
their Accessibility grant on the next `brew upgrade`. The scripting addition
gets a hardened-runtime signature and Dock will not load it. The version
loses its `-plus.<n>` suffix and the formula and `--version` disagree. Each of
those is a value here, recorded in a baseline and guarded by a rule.

## What it covers

| section | records | fails when |
|---|---|---|
| `toolchain` | rustc/cargo and the active toolchain, installed targets, `rust-version` and toolchain pins in the tree (`rust-toolchain*`, `.cargo/config.toml`), Xcode, clang, ld, both SDKs in play (Xcode's and `xcrun`'s), the env vars that steer a build | never on its own: this is context. A check prints which toolchain built each side. It does flag a pre-27 linker with the 27 SDK (the `arm64e.x1` break) and a `rust-version` newer than the compiler |
| `build` | `cargo check --locked --all-targets` and `cargo build --locked --profile release-fast --bins`: pass/fail, warning count, warning kinds and the warnings themselves (workspace only, deduplicated across targets), cargo's own warnings; `cargo check --bins --target x86_64-apple-darwin`, because release.yml builds it; the OSAX agreement unit test; optionally `cargo +X check` on other toolchains | any of those fails; new warnings are for review |
| `osax` | `OSAX_VERSION` in `src/osax/common.h` and `src/sys/osax.rs`, the arguments `sa load` signs with, the vendored sources, build.rs's `-arch` list; for build.rs's `loader` and `payload` in `OUT_DIR`: architectures, per-slice LC_BUILD_VERSION, dylibs and signature, and what `codesign -f -s -` (what `sa load` does) leaves on a copy; whether both are embedded byte-for-byte in `rift` | the versions disagree; anything but an ad-hoc signature, or a hardened runtime flag, on any slice; arm64e missing; `sa load`'s codesign gaining `-o runtime`; a sliced or missing artefact |
| `binaries` | `rift --version` and `rift-cli --version`; the long help of every command path of both binaries (120 and 113 today); `lipo -archs`; LC_BUILD_VERSION platform/minos/sdk/linker per slice; every linked dylib and framework; sizes; the embedded Info.plist | the version is not `<semver>-plus.<n>[+<12 hex>[.dirty]]` or disagrees with Cargo.toml or with what build.rs gives for git as it is; a command disappears; rift-cli accepts something rift does not, or prints different help for a shared command; the embedded plist has another bundle id or an unexpanded `@VERSION@`. Size beyond 15%, dylib and SDK changes are for review |
| `signing` | the justfile's identity, and whether the keychain has it; how its `_install` swaps the build (for the app: assembled by `scripts/bundle-app.sh`, signed whole and renamed in; before it: binaries renamed into place, the service's fixed-path copy; the loaded agent restarted); `Rift.app` assembled and signed the way release.yml does: requirement, `--verify --strict`, hardened runtime, whether its rift starts; the certificate's expiry; a copy of the release-fast `rift` signed the way `just dev` signs and once the way release.yml does (`--options runtime`, no timestamp): designated requirement, identifier, team, authorities, `--verify --strict`, and whether the hardened copy still starts (`--version`); the same for `rift-cli`; `assets/Info.plist`'s bundle identifier and placeholders | the identity is missing or ad-hoc; the designated requirement is cdhash-pinned, does not name the bundle id, or changed at all (every TCC grant keyed to the old one is void); the hardened copy does not start; the bundle identifier changed; `Rift.app` fails to assemble, verify or start; `just dev` replaces the executable inside a signed bundle |
| `versioning` | Cargo.toml's version read both ways release.yml reads it, Cargo.lock's `rift-wm`, the fork suffix and the newest upstream `vX.Y.Z` HEAD contains, CHANGELOG.md's sections (first, versions, kinds of subsection, the release notes release.yml would extract), the tag `v<version>` (exists, annotated, ancestor of HEAD, version at the tag), the release state, release.yml's agreement checks re-implemented in Python (and cross-checked against release.yml's own steps, which the decision table runs), and every `[profile.*]` in Cargo.toml | any of release.yml's checks would refuse `v<version>`; Cargo.lock lags; the suffix is gone; `<upstream>` is older than the upstream release HEAD contains; the version is untagged with no CHANGELOG section; the tag is elsewhere; the release profile starts stripping |
| `workflows` | every `.github/workflows/*.yml`: keys repeated within one mapping, triggers, permissions, runners, actions used, secrets, vars, every owner/repo it names and how (dispatch, checkout with a token, `*_REPO`, `gh --repo`, URL), whether it pushes commits or tags, the cargo commands it runs; other `.github/` files by hash; the release workflow's signing facts and a **decision table**: release.yml walked for `MACOS_SIGNING` unset/adhoc/signed/notarized/bogus, each with every secret it names set and with none, running the steps that decide the signature for real in a sandbox with a recording `codesign` | a workflow repeats a key (GitHub refuses the file; the v0.5.10 sync left two `ref:`s in release.yml); a workflow appears (review) or a required one goes; a **hazard** appears: a write to a repo outside `performave/` (upstream's docs dispatch), a push that creates tags (tag.yml), a release runner on `-latest`; the signing contract breaks — mode not from `vars.MACOS_SIGNING`, any secret read when nothing is to be signed with it, a step's `if:` reading secrets, the steps taken depending on whether secrets are set, a silent ad-hoc fallback when they are missing, no hardened runtime, an `--identifier` override, an unknown mode not stopping the run; tap.yml and the release disagreeing on the asset name; an archive without `Rift.app` (or, before it, `rift`), `rift-cli` and `rift.default.toml`; `Rift.app` not assembled by `scripts/bundle-app.sh` |
| `hygiene` | every `rustfmt`/`cargo fmt` invocation in the justfile and in every workflow's `run:` scripts, the `--no-merges --not --remotes=upstream` subtraction in the justfile and test.yml, whether either reads `(cherry picked from …)` trailers, `src/osax/LICENSE-yabai`, README size and its install line, relative links and heading anchors in README.md, AGENTS.md, CONTRIBUTING.md and tracked `docs/*.md`, docs nothing links to | `cargo fmt` anywhere, `--all`, or rustfmt without `--skip-children`; the subtraction gone; the license gone; README over 8 KiB or without `brew install performave/tap/rift-plus`; a new broken link |

The OSAX agreement is also guarded by the unit test
`sys::osax::tests::version_matches_the_payload_header` in `src/sys/osax.rs`;
the build section runs it by name and fails if it is gone, and the osax
section checks the same agreement itself from the two files.

`rift` and `rift-cli` are not identical by design: `rift` also has `sa` (seven
paths) and the window manager's own flags. "Identical" is checked as: every
command `rift-cli` accepts, `rift` accepts with the same help, its usage line
aside. The extras are recorded, and a new one is for review.

## Running it

```sh
harness/build-release/check.py --check                 # this checkout against the newest baseline
harness/build-release/check.py --check --worktree      # a clean detached worktree of HEAD instead
harness/build-release/check.py --check --static        # files and git only, in seconds
harness/build-release/check.py --selftest              # prove it fails
harness/build-release/check.py --baseline --worktree --also-check-toolchain 1.100.0
```

After the v0.8.6 merge, which needs Rust 1.100 (the `cgs` crate uses
`AtomicUsize::try_update`):

```sh
harness/build-release/check.py --check --worktree --toolchain 1.100.0 --also-check-toolchain stable
```

`--toolchain X` builds with `cargo +X` in a target directory of its own
(`target/harness-build-release/<X>`, or `worktree-<X>` with `--worktree`: one
per checkout path, because of the build.rs problem below), never in the
shared `target/`, so the
`target/release-fast` binaries other people use are not replaced by another
compiler's. `--also-check-toolchain Y` only records whether `cargo +Y check
--all-targets` passes, which is how a check says the baseline compiled on
1.94.1 and 1.100.0 and the merge compiles on 1.100.0 alone. `--sections
workflows,versioning` narrows a run; `--against <name>` picks a baseline;
`--out <dir>` writes the run's own recording next to it for a manual diff.

`--worktree` adds a detached worktree of HEAD at
`$TMPDIR/rift-build-release-worktree-<8 hex>`, one path per checkout so that
runs from several worktrees at once leave each other alone, builds it in
`target/harness-build-release/worktree`, and removes it afterwards. Use it
whenever someone else is editing the checkout: it measures HEAD and nothing
else.

How long: `--static` under 2 seconds. A full run in the shared checkout with
a warm target directory, about 40 seconds (most of it the help walk, 233
invocations, and cargo confirming nothing changed). `--worktree` builds in a
target directory of its own: about 2 minutes the first time (3.7 GB, plus
about 0.5 GB per `--also-check-toolchain`), about 30 seconds after.
`--selftest` about 30 seconds, and never runs cargo. Cargo's "Blocking
waiting for file lock" lines are echoed as they happen: the target directory
is shared, and a wait is not a hang.

### Exit status and severities

| exit | meaning |
|---|---|
| 0 | nothing changed that it guards or reports for review |
| 1 | at least one **regression**: a rule broke, or a guarded value moved the wrong way |
| 2 | something it guards could **not be measured** (keychain prompt, a poisoned target directory, an unreadable workflow) |
| 3 | only changes **to review**: possibly deliberate, a person decides |

`standing` lines are problems the baseline already carries, printed every run
and never failing; a new one of the same kind is a regression. `info` lines
are context: versions, toolchains, things that got better.

`--baseline` refuses to record while a rule fails (exit 1, nothing written)
unless given `--force`, and lists what it records as standing.

## Baselines

`baseline/<git describe --tags --always --dirty>/`, one JSON file per section
plus `meta.json` (commit, commit time, the `rift --version` measured, the
toolchain line, harness format). `--check` takes the newest by commit time.
Keys are sorted, nothing depends on the clock, absolute paths are scrubbed to
`<repo>`/`<tmp>`/`~`, and keys starting with `_` (the describe string, commits
since the tag, the host's macOS build, the list of installed toolchains) are
recorded for the reader and never compared. Sizes are compared with a
tolerance (15% for the binaries, 25% for the scripting addition); everything
else exactly.

The baseline committed now, `v0.5.10-plus.9-6-ga51dbac`, was recorded with
`--worktree --also-check-toolchain 1.100.0`: HEAD a51dbac, rustc 1.94.1
(stable) with a 1.100.0 check beside it, Xcode 27.0 (27A266a), ld-27037.1.
The tree compiles on both with 0 warnings on 1.94.1 and 2 on 1.100.0 (two
`deprecated` uses of `std::f64::NAN`/`NEG_INFINITY` in `src/sys/screen.rs`).
When a later run's compiler differs from the baseline's, its `cargo check`
warnings are compared with the baseline's own check on that compiler where
one was recorded, so a new compiler's lints are not read as the merge's.

## The release decision table

release.yml is walked the way Actions would walk it: `if:` conditions and
`${{ }}` values are evaluated with short-circuiting (so `mode != 'adhoc' &&
secrets.X || ''` does not read the secret in adhoc mode, and the secrets
context records every read), step outputs and `GITHUB_ENV` carry forward, and
a failed step skips the rest. The steps that decide the signature — choosing
the mode, the tag and metadata checks, the codesign step, release notes — run
for real under `/bin/bash -e` in a sandbox whose `PATH` holds a few text tools
and a `codesign` that only writes its arguments down; anything else a step
needs fails it with 127. Build, archive, notarize and the release action are
assumed to succeed and are not run. A step that signs but needs a tool the
sandbox lacks (upstream's needs `openssl` and `security`) is reported as not
measured rather than guessed at.

Today's table, which the contract in docs/ci-setup.md predicts: unset and
`adhoc` sign both binaries ad-hoc with the hardened runtime and read no
secret, with or without secrets set; `signed` and `notarized` sign with
`APPLE_SIGNING_IDENTITY` and a secure timestamp, `notarized` alone
notarizes; without secrets both fail at the codesign step ("needs the
APPLE_SIGNING_IDENTITY secret") rather than falling back; `bogus` stops at
"Choose signing mode".

## What it already found

- **Release builds are stripped.** `[profile.release]` has `strip = true`
  (upstream's `c6283c2`, in every fork release since 0.5.3-plus.1), so
  `cargo build --release`, which release.yml ships, drops the symbols and
  debuginfo `debug = 1` asks for. CHANGELOG.md ("The release profile ships
  unstripped, so crash reports symbolicate"), release.yml's comment and the
  catalogue's BR-09 all say the opposite. A release-profile build in
  `target/release` has 473 symbols and none of rift's own; release-fast has
  about 37,000. Upstream's `261a980 feat: unstripped release profile` added a
  separate `[profile.profiling]` and left `release` alone. Recorded as
  standing, and fixed in the v0.8.6 sync's port 10 (`strip = false`).
- **tag.yml is live.** It came with the v0.5.10 sync and was never declined;
  only docs.yml was. It runs on every push to main that changes Cargo.toml.
  For each release from 0.5.10-plus.2 to plus.9 it said "already exists at
  this commit", because `just tag` and `--follow-tags` push the tag in the
  same push. A version bump pushed without its tag, as the sync's own was, is
  the case where it creates and pushes `v<version>` itself: that is what made
  the unasked-for `v0.5.10-plus.1`. Upstream v0.8.6 has the same file, byte for
  byte, so a merge leaves it in place. Recorded as a standing hazard, and
  deleted in the v0.8.6 merge.
- **build.rs bakes its checkout path in.** `build_osax` finds `src/osax`
  with `env!("CARGO_MANIFEST_DIR")`, fixed when the build script is compiled.
  Cargo hashes a workspace by relative paths, so a copy of the tree built into
  the same target directory leaves a build-script binary that this checkout
  reuses, pointed at the copy: `clang: error: no such file or directory:
  '<copy>/src/osax/payload.m'`, and `cargo check` fails in the main checkout
  until build.rs is recompiled. Seen on 2026-11-22 after another harness built
  a temporary copy into `target/`. `std::env::var("CARGO_MANIFEST_DIR")` is the
  fix. Recorded as standing; the build section reports the symptom as not
  measured, with the remedy, and this harness keeps one target directory per
  checkout path for that reason.
- **The format gate does not read cherry-pick trailers.** The catalogue's
  BR-05 says CI honours `(cherry picked from …)`; neither test.yml nor the
  justfile has ever mentioned it. It matters only if upstream is taken in by
  cherry-pick again rather than merged.
- Two SDKs in one build: the Rust binaries are stamped `sdk 27.0` (Xcode's
  linker driver), the scripting addition `sdk 27.2` (`xcrun clang`, which
  resolves the Command Line Tools' SDK on this machine). Not a bug; it is why
  the toolchain section records both.
- The payload's own install name is the absolute `OUT_DIR` path of the build
  that made it, so every build's bytes differ and the builder's checkout path
  ships inside `rift`. Harmless to `dlopen`, but it is why artefact hashes are
  not compared.

## False failures

- **A dirty tree.** Uncommitted changes to tracked files make the version
  `+<hash>.dirty` and are compiled in. The check holds the version to what
  build.rs gives for git *as it is*, so this is not a failure by itself — but
  a file build.rs does not watch (anything outside `src/`, `Cargo.*`,
  `build.rs`, `assets/`, `crates/`) can make the tree dirty without rerunning
  build.rs, and the binary then still claims a clean tree. That is reported
  for review with the explanation; `touch build.rs` or `--worktree`.
- **The keychain prompt.** Signing the copies uses the login keychain's
  private key; if `codesign` is not allowed to use it, macOS asks, and an
  unanswered prompt times out after two minutes as NOT MEASURED, not as a
  signing regression. Answer it with "Always Allow" once, or run where someone
  can.
- **A target directory another checkout built into** (see above): NOT
  MEASURED with `touch build.rs` as the remedy. `--worktree` never sees it.
- **A different toolchain or Xcode.** The SDK stamp, the linker version, sizes
  and warnings follow the toolchain. The header prints both sides' toolchains
  first; read them before reading an SDK or size change as the merge's.
- **`/usr/bin/python3`** is an xcrun shim that exports `SDKROOT` (the Command
  Line Tools' SDK, 27.2 here) to everything it starts, which would move the
  binaries' SDK stamp from Xcode's 27.0. The harness drops an `SDKROOT` that
  came that way and says so in its header; to build against a chosen
  `SDKROOT`, run it with another python3 (the shebang finds Homebrew's).
- **The certificate's last 30 days** are a review item, and the only clock the
  harness reads. The free Apple Development certificate is valid until
  2027-11-02.
- **x86_64 not installed for a toolchain** (1.100.0 had only aarch64 at
  first): reported for review as not checked, with the `rustup target add` to
  run.
- **Documents still being written.** Only tracked files are link-checked, so
  someone's draft in `docs/` is not this tree's broken link.
- **The selftest's upstream case** needs upstream v0.8.6's blobs locally (the
  remote is a `blob:none` partial clone and the harness never fetches); it
  says skip otherwise.

## The selftest

`--selftest` copies the tracked tree to a temporary directory once per case,
mutates the copy, and requires the expected finding at the expected
severity; an unmodified copy, and the newest baseline compared with itself,
must come out clean. Cases: OSAX_VERSION drift, `sa load` signing with the
hardened runtime, build.rs dropping arm64e, Cargo.lock lagging, a bare
upstream version, a version ahead of the upstream HEAD contains, a renamed
CHANGELOG section, docs.yml coming back, signing chosen by whether a secret
is set, the hardened runtime dropped, an `--identifier` override, an unknown
mode accepted, a second `ref:` in release.yml's checkout, `macos-latest`,
tap.yml and release.yml disagreeing on the asset, test.yml deleted, `cargo
fmt --all` in the justfile, `--skip-children` and the upstream subtraction
dropped from the CI gate, a README past 8 KiB or
without its install line, broken file and heading links, LICENSE-yabai
dropped, upstream's bundle identifier, an ad-hoc justfile identity, an
`@VERSION@` placeholder embedded unexpanded; then upstream v0.8.6's workflows
and Info.plist taken wholesale. On recorded baselines: a dropped framework, doubled size, a
removed and a changed command, a rift-cli-only command, a version without the
suffix or disagreeing with git, a placeholder in the embedded plist, new
warnings, a failed build, a reused foreign build script (not measured, not a
regression), the release profile starting to strip, build.rs starting to bake
its path, a certificate-signed payload, a changed and a cdhash-pinned
designated requirement, a new hazard, and a toolchain change that must be
reported without failing. On real files: an
ad-hoc signed `rift` (cdhash requirement), and copies of the payload signed
with the hardened runtime and thinned to x86_64.

The upstream case is also the best preview of the merge: taking upstream's
release.yml, docs.yml, rust.yml and Info.plist wholesale is reported as a
signature mode that no longer comes from `MACOS_SIGNING`, no hardened runtime,
`--identifier git.acsandmann.rift`, an archive of `Rift.app` the formula does
not expect, an asset name tap.yml would 404 on, writes to
`acsandmann/homebrew-tap` and dispatches to `acsandmann/rift-docs`, `cargo
+nightly fmt --all`, and the bundle identifier `git.acsandmann.rift`. Its
`@VERSION@` placeholders were on that list until the merge took upstream's
version stamp (`92e086d3`): `rift.rs` now embeds the copy `build.rs` expands,
so a placeholder no longer reaches the binary, and the placeholder case above
proves the rule from the other side.

## What it does not do

- Build the full `release` profile (thin LTO), a universal binary, or sign
  with a timestamp or notarize: those need CI's runner, Apple's servers or
  twice the time. The x86_64 check and the hardened-runtime copy are the
  local stand-ins.
- Read GitHub: repository variables, secrets and run history are not
  consulted. The decision table covers what the workflow does with each value.
- Run `uses:` actions (checkout, toolchain, certificate import, release); they
  are assumed to succeed.
- Load the scripting addition or touch `/Library/ScriptingAdditions`, the
  sudoers rule, Dock, the Cellar or the running rift.
