#!/bin/bash
set -euo pipefail
test -r /opt/mega2-full-test/runner.py && test -S /run/mega2-gate/once.sock || { echo 'trusted-full-test runner required' >&2; exit 78; }
exec /usr/bin/python3 -I /opt/mega2-full-test/runner.py request
