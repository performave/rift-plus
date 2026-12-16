#!/usr/bin/env bash
# Assemble Rift.app around a built `rift`. Signing is left to the caller,
# which signs the whole bundle: release.yml with the hardened runtime, `just
# dev` with the developer's certificate, the formula's --HEAD build ad-hoc.
#
#   scripts/bundle-app.sh <rift binary> <output .app> [version]
#
# Why a bundle at all: macOS keys a bare executable's Accessibility grant on
# its path as well as its signature, and every Homebrew version lives at a
# path of its own. An app's grant is keyed on its bundle identifier and
# signature instead, so it follows the app from one version to the next
# without the fixed-path copy the formula used to keep.
#
# The version defaults to Cargo.toml's, read the way the justfile's
# `_cargo-version` reads it. It has to be the one build.rs stamped into the
# binary's embedded Info.plist, which is checked below: two copies of the
# bundle's identity that disagree are worse than one.
set -euo pipefail

if [ $# -lt 2 ] || [ $# -gt 3 ]; then
    echo "usage: $0 <rift binary> <output .app> [version]" >&2
    exit 2
fi

root="$(cd "$(dirname "$0")/.." && pwd)"
binary="$1"
app="$2"
version="${3:-$(sed -n '/^\[package\]/,/^\[/p' "$root/Cargo.toml" | sed -n 's/^version = "\(.*\)"/\1/p' | head -1)}"

if [ ! -f "$binary" ]; then
    echo "bundle-app: no binary at $binary" >&2
    exit 1
fi
if [ -z "$version" ]; then
    echo "bundle-app: could not read the version from $root/Cargo.toml" >&2
    exit 1
fi

rm -rf "$app"
mkdir -p "$app/Contents/MacOS"
cp "$binary" "$app/Contents/MacOS/rift"
chmod 755 "$app/Contents/MacOS/rift"
sed "s/@VERSION@/${version}/g" "$root/assets/Info.plist" > "$app/Contents/Info.plist"
plutil -lint -s "$app/Contents/Info.plist"

# Every slice must embed the same Info.plist the bundle carries (upstream's
# 92e086d3 checks the same). A mismatch means the binary was built from a
# different version, or assets/Info.plist changed under it.
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
plutil -convert xml1 -o "$tmp/bundle.plist" "$app/Contents/Info.plist"
for arch in $(lipo -archs "$app/Contents/MacOS/rift"); do
    otool -arch "$arch" -P "$app/Contents/MacOS/rift" | sed -n '/^<?xml/,$p' > "$tmp/embedded.plist"
    if [ ! -s "$tmp/embedded.plist" ]; then
        echo "bundle-app: the $arch slice of $binary embeds no Info.plist" >&2
        exit 1
    fi
    plutil -convert xml1 "$tmp/embedded.plist"
    if ! cmp -s "$tmp/bundle.plist" "$tmp/embedded.plist"; then
        echo "bundle-app: the $arch slice embeds an Info.plist that differs from the bundle's (version ${version}?):" >&2
        diff "$tmp/embedded.plist" "$tmp/bundle.plist" >&2 || true
        exit 1
    fi
done

echo "bundle-app: assembled $app (${version})"
