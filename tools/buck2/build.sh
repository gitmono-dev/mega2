#!/bin/sh
# Run from the Buck2 cell root. Keep Cargo's writes off the ScorpioFS mount.
set -eu
out=$1
shift
sdk=/opt/mega2-sdk
if [ ! -x "$sdk/bin/cargo" ]; then
    echo "Mega2 Rust SDK missing. See docs/buck2.md for the Docker build." >&2
    exit 1
fi
if ! sha256sum --check --quiet "$sdk/inputs.sha256"; then
    echo "The Cargo inputs or SDK recipe changed. Rebuild the Mega2 Buck2 image." >&2
    exit 1
fi
if [ "$1" = --compile-scope ]; then
    helper=$2
    scope=$3
    shift 3
    if /usr/bin/python3 -IB "$helper" "$scope" "$0" "$out" "$@"; then
        exit 0
    else
        rc=$?
        # A busy or unavailable slot can run privately. Never mask a build failure.
        [ "$rc" -eq 75 ] || exit "$rc"
        echo "mega2_cargo_cache=bypass" >&2
    fi
fi
umask 022
work=$(mktemp -d /tmp/mega2-buck.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM
mkdir "$work/package" "$work/home"
cp --parents -- "$@" "$work/package/"
cp -R "$sdk/cargo" "$work/cargo"
(
    cd "$work/package"
    export HOME="$work/home" CARGO_HOME="$work/cargo" CARGO_TARGET_DIR="$work/target"
    export PATH="$sdk/bin:/usr/bin:/bin" CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=2
    export CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0
    cargo build --frozen --package mega2 --bin mega2
)
cp -- "$work/target/debug/mega2" "$out"
test -x "$out"
