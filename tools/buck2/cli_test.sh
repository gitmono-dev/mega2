#!/bin/sh
# Both the build action and the native Buck2 test exercise the same executable.
set -eu
bin=$1
report=${2:-}
test -x "$bin"
version=$("$bin" --version)
case "$version" in "mega2 "[0-9]*) ;; *) echo "bad version" >&2; exit 1 ;; esac
"$bin" service --help >/dev/null
if "$bin" __mega2_invalid_command__ >/dev/null 2>&1; then
    echo "invalid command unexpectedly accepted" >&2
    exit 1
fi
result="PASS mega2 CLI: version, service help, invalid command ($version)"
printf '%s\n' "$result" >&2
if [ -n "$report" ]; then
    printf '%s\n' "$result" >"$report"
fi
