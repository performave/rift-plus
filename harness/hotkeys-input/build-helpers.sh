#!/usr/bin/env bash
# build-helpers.sh -- compile this harness's three guest helpers in the guest.
#
#   harness/hotkeys-input/build-helpers.sh          from the host: push and build
#
# Built in the guest, against the guest's own SDK, into ~/rift-harness/bin.
# The names are this harness's alone (keytool, taptool, keysink); anything
# already at one of them that this script did not put there is left alone and
# the build stops, because another harness's helper of the same name is not
# ours to replace.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
SSH="$REPO/scripts/vm-ssh"

"$SSH" 'mkdir -p ~/rift-harness/hotkeys-input/src ~/rift-harness/bin'
for f in keytool.m taptool.m keysink.m; do
    "$SSH" "cat > ~/rift-harness/hotkeys-input/src/$f" < "$HERE/helpers/$f"
done
"$SSH" 'set -e
cd ~/rift-harness/hotkeys-input/src
BIN=~/rift-harness/bin
OURS=~/rift-harness/hotkeys-input/built-helpers
touch "$OURS"
build() {
    name=$1; shift
    if [ -e "$BIN/$name" ] && ! grep -qx "$name" "$OURS"; then
        echo "refusing to replace $BIN/$name: this harness did not build it" >&2
        exit 1
    fi
    clang -fobjc-arc -O2 "$@" -o "/tmp/hotkeys-input-$name" "$name.m"
    mv -f "/tmp/hotkeys-input-$name" "$BIN/$name"
    grep -qx "$name" "$OURS" || echo "$name" >> "$OURS"
    echo "built $BIN/$name"
}
build keytool -framework CoreGraphics -framework Foundation
build taptool -framework CoreGraphics -framework Foundation -framework Carbon -framework ApplicationServices
build keysink -framework Cocoa'
