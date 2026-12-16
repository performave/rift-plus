# Releasing

Releases are produced by [`.github/workflows/release.yml`](../.github/workflows/release.yml)
when a version tag is pushed. You should never need to build one by hand.

> One-time setup — the signing mode, GitHub secrets — lives in
> [ci-setup.md](ci-setup.md). Read that first if releases have never run here.

## TL;DR

```sh
just bump 0.8.6-plus.2          # Cargo.toml + Cargo.lock, after confirming
$EDITOR CHANGELOG.md            # move [Unreleased] under the new version, dated
git commit -am "chore(release): 0.8.6-plus.2"
just tag                        # annotated tag from Cargo.toml, with guards
git push origin main --follow-tags
```

After an upstream sync the version is already bumped and its section already
written; the release commit only dates it. See
[A version waiting to be tagged](#a-version-waiting-to-be-tagged).

Pushing the tag builds, signs, and opens a **draft** release. It also notarizes
when the `MACOS_SIGNING` variable is `notarized` (see
[Signing](#signing-and-notarization)). Review the draft in the Releases tab and
publish it. Publishing bumps the Homebrew formula.

## Versioning

Semver with a fork suffix: `<upstream>-plus.<n>`.

```
0.8.6-plus.1, 0.8.6-plus.2, then 0.9.0-plus.1 after merging upstream v0.9.0
```

`-plus.n` is a semver prerelease identifier, so it is valid and orders correctly
within the fork's own line. It sorts *below* a bare `0.8.6`, which never matters
because `rift-plus` is its own formula, separate from upstream's `rift`.

`Cargo.toml` is the source of truth. The tag is `v` + that version. The
`<upstream>` part names the newest upstream release `HEAD` contains, so it
moves with the sync merge itself, not with the release after it.

## A version waiting to be tagged

Normally the version moves only in the release commit, and new entries wait
under `## [Unreleased]`. A sync is different: from the merge commit on, `HEAD`
contains a newer upstream release, and the version has to say so. The merge
therefore bumps it to `<upstream>-plus.1` and opens that version's section at
once, undated:

```markdown
## [Unreleased]

## [0.8.6-plus.1] - Unreleased
```

Until the tag, that section is the release being assembled: each port of the
sync adds its entry there, and takes its line off the section's "Not ported
yet". The release commit then replaces `Unreleased` with the date, folds in
anything that landed under `[Unreleased]` meanwhile, and points the
`[Unreleased]` link at the new tag. `just tag` refuses a section that still
says `Unreleased`. Release notes only ever come from a section with a date.

The workflow and `just tag` look for a heading that starts `## [<version>]`, so
the form above passes both; harness/build-release reads an untagged version
without such a section as a regression.

## The recipes

| recipe | what it does |
|---|---|
| `just bump <version>` | rewrites `Cargo.toml`, refreshes `Cargo.lock`, after showing both and confirming |
| `just tag` | annotated tag from `Cargo.toml`'s version, once its changelog section is dated |
| `just untag <version>` | deletes the tag locally and on origin, and offers to delete its release |

Each guards the mistakes that are easy to make and annoying to undo:

- **Bare versions only.** `just bump v1.2.3` is refused, because the `v` is
  added when tagging and `vv1.2.3` is a tag nobody wants to chase.
- **Malformed semver is refused**, against semver.org's own grammar.
- **`bump` is idempotent.** Already at the target with a matching lockfile? It
  says so and stops. `Cargo.toml` bumped but `Cargo.lock` left behind — the
  usual state after a half-finished attempt — is detected and finished, rather
  than bumped a second time.
- **`tag` is annotated**, so `git push --follow-tags` carries it. It refuses a
  dirty tree, a lockfile that disagrees with `Cargo.toml`, a missing changelog
  section or one still marked `Unreleased`, and a tag that already exists.
- **`untag` confirms first**, then checks for a release on that tag and *asks*
  rather than assuming. The release action upserts, so leaving it is the right
  answer when you are about to re-tag the same version.

## What the workflow does

On a `v*` tag push, a `macos-26` runner:

1. **Validates the tag** as semver, with a specific error for a doubled `v`, and
   reads the signing mode from `MACOS_SIGNING`. An unknown value stops the run.
2. **Checks the metadata agrees**: `Cargo.toml`, the `rift-wm` entry in
   `Cargo.lock`, and a `## [<version>]` heading in `CHANGELOG.md`. A bumped
   `Cargo.toml` with a stale lockfile means the bump was never committed
   properly, so it fails here rather than shipping.
3. **Imports** the signing certificate into a throwaway keychain. Skipped when
   the mode is `adhoc`.
4. **Builds** `aarch64` and `x86_64` in one cargo invocation, so the two
   targets build side by side, `lipo`s them universal and checks that each
   binary holds both slices. Not stripped: the release profile keeps the
   symbol table, so crash reports name rift's own functions.
5. **Assembles `Rift.app`** around `rift` with
   [`scripts/bundle-app.sh`](../scripts/bundle-app.sh), which also checks that
   every slice embeds the same `Info.plist` the bundle carries. rift ships as
   an app because macOS keys an app's Accessibility grant on its bundle id and
   signature, where a bare executable's is keyed on its path too, and every
   Homebrew version lives at a path of its own.
6. **Codesigns** `Rift.app`, as a whole, and `rift-cli` with the hardened
   runtime, and prints the app's designated requirement, which is what every
   user's grant is keyed to. Under `signed` or
   `notarized` that uses the certificate and a secure timestamp. Under `adhoc`
   it is an ad-hoc signature with no timestamp.
7. **Notarizes** with `xcrun notarytool submit --wait` and an App Store Connect
   API key, and staples the ticket to `Rift.app`. Only when the mode is
   `notarized`.
8. **Assembles** `rift-plus-universal-macos-<version>.tar.gz` (`Rift.app`,
   `rift-cli` and `rift.default.toml`) and a `.sha256` beside it.
9. **Extracts the release notes** from the matching `CHANGELOG.md` section.
10. **Opens a draft release** with both files attached.

The archive held bare `rift` and `rift-cli` before the app. A formula from
then cannot install it, and `tap.yml` only moves `version` and `sha256`, so the
tap's formula takes either layout. Push the tap's formula before publishing
the first release with the app, or the bump points an old formula at an
archive it cannot install.

Publishing the draft fires [`tap.yml`](../.github/workflows/tap.yml), which
verifies the checksum file against the tarball and bumps `Formula/rift-plus.rb`
in [performave/homebrew-tap](https://github.com/performave/homebrew-tap).

### Why the tap bump is a separate workflow

A draft release's asset URLs 404 for everyone but you. Bumping the formula at
build time would point `brew` at a download that does not exist yet, so the bump
waits for the release to actually be published.

## Signing and notarization

The `MACOS_SIGNING` repository variable picks the signature. The table and the
secrets each mode needs are in [ci-setup.md](ci-setup.md#signing-modes).

| mode | when |
|---|---|
| `adhoc` (unset) | no certificate at all |
| `signed` | now: the free account's Apple Development certificate, while there is no paid Apple Developer account |
| `notarized` | a paid account again, with a Developer ID |

The choice is not cosmetic. macOS records the Accessibility grant against a
binary's designated requirement, and an ad-hoc signature pins that to a cdhash
which changes on every build. So after every upgrade, an ad-hoc rift has lost
Accessibility and respawns in a launchd loop until the grant is approved again.
The formula's caveats say so when the installed binary is ad-hoc. A certificate
gives a stable requirement that survives upgrades. Notarization only adds a
quiet Gatekeeper for a tarball downloaded by hand: Homebrew does not quarantine
what a formula installs.

The one thing never to hardened-sign is the scripting addition's loader and
payload: they are written to `/Library/ScriptingAdditions` and ad-hoc signed at
`rift sa load` time, because they run inside Dock. Signing the main binary does
not affect them.

## If something fails

| symptom | cause |
|---|---|
| "tag has a doubled 'v' prefix" | `just tag` adds the `v`; pass bare versions to `bump`/`untag` |
| "Cargo.lock says X, tag says Y" | the bump was not committed — `just bump <version>` again, then commit |
| "CHANGELOG.md has no section" | release notes come from it; add the heading |
| "still says Unreleased" (`just tag`) | the version's section is undated; put the release date in the heading |
| `lipo ... -verify_arch` fails | one architecture's build left no slice; read the build step's log above it |
| cert import fails | bad `APPLE_CERTIFICATE` base64 or wrong password — see [ci-setup.md](ci-setup.md) |
| notarytool `Invalid` | binary not signed with `--options runtime` / `--timestamp`, or not a Developer ID cert |
| tap not bumped | `HOMEBREW_TAP_TOKEN` missing; the workflow warns and skips. Edit `version` and `sha256` in the formula by hand |
