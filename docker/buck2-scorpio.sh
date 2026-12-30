#!/bin/sh
# Orion starts one Buck2 process per attempt with a restricted environment.
# Bound its parallel input hashing before it reaches the FUSE read queue.
set -eu
export BUCK2_IO_SEMAPHORE=4 BUCK2_IO_THREADS=2
export BUCK2_MAX_BLOCKING_THREADS=8 BUCK2_RUNTIME_THREADS=2
exec /usr/local/bin/buck2 "$@"
