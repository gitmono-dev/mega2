#!/bin/sh
set -eu
bin=$1
manifest=$2
lock=$3
out=$4
version=$(sed -n '/^\[package\]$/,/^\[.*\]$/s/^version = "\([^"]*\)"$/\1/p' "$manifest")
test -n "$version"
actual=$("$bin" --version)
test "$actual" = "mega2 $version"
"$bin" service --help >/dev/null
hash=$(sha256sum "$bin")
lock_hash=$(sha256sum "$lock")
printf '%s\nbinary_sha256=%s\nlock_sha256=%s\n' "$actual" "${hash%% *}" "${lock_hash%% *}" > "$out"
cat "$out" >&2
