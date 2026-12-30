#!/usr/bin/env bash
# Executed only in an operator-approved snapshot by trusted_full_test.py.
set -euo pipefail
: "${MEGA2_FULL_RESULTS:?}" "${MEGA2_IT_PROJECT:?}" "${CARGO_TARGET_DIR:?}"
[[ "$MEGA2_IT_PROJECT" =~ ^mega2-full-[0-9a-f]{24}$ ]]
out="$MEGA2_FULL_RESULTS"
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-2}" RUST_BACKTRACE=1
export NO_PROXY="localhost,127.0.0.1,::1,host.docker.internal"
export no_proxy="$NO_PROXY"
export MEGA2_IT_NETWORK="$MEGA2_IT_PROJECT-net" MEGA2_IT_GIT_WORKDIR="$TMPDIR/git"
export MEGA2_IT_PG_PORT=0 MEGA2_IT_REDIS_PORT=0 MEGA2_IT_RUSTFS_PORT=0 MEGA2_IT_RUSTFS_CONSOLE_PORT=0
source scripts/lib/mega2-it.sh
stage() {
    printf '%s %s\n' "$(date -u +%FT%TZ)" "$1" | tee -a "$out/stages.log"
}
stage prerequisites
export CARGO_TERM_COLOR=never
pkg-config --exists openssl
test -r "$(pkg-config --variable=includedir openssl)/openssl/ssl.h"
protoc --version
rustc +stable --version
cargo +nightly fmt --version
cargo clippy --version
cargo nextest --version
[[ "$(cargo-nextest --version | awk 'NR==1 { print $2 }')" == 0.9.143 ]]
printf '%s\n' tests/*.sh >"$out/shell-inventory.txt"
# Do not silently miss shell gates when the workflow changes.
if grep -E '(^|[[:space:]])(\./)?tests/[^ ]+\.sh' .github/workflows/repository-gates.yml; then
    echo 'Review new shell gates before running this adapter' >&2
    exit 78
fi
stage formatting
rc=0
cargo +nightly fmt --all --check || rc=1
stage clippy
cargo clippy --all-targets --all-features -- -D warnings || rc=1
stage build
cargo build
cargo build -p mega2 --features fastcdc
export MEGA2_IT_WH06_FASTCDC_ON_BIN="$CARGO_TARGET_DIR/wh06-fastcdc-on/debug/mega2"
mkdir -p "$(dirname "$MEGA2_IT_WH06_FASTCDC_ON_BIN")"
cp "$CARGO_TARGET_DIR/debug/mega2" "$MEGA2_IT_WH06_FASTCDC_ON_BIN"
cargo build --bins --tests
stage inventory
cargo nextest list --workspace --message-format json >"$out/inventory.json"
cargo test --lib -- --list >"$out/lib-list.txt"
python3 tools/buck2/gate_report.py inventory "$out" || rc=1
stage dependencies
mega2_it_prepare_git_workdir
dc=(docker compose -p "$MEGA2_IT_PROJECT" -f docker/docker-compose.test.yml -f "$TMPDIR/isolated.json" --profile git)
"${dc[@]}" up -d --no-build --wait --wait-timeout 180 postgres redis rustfs rustfs-init git-cli
port() {
    local address
    address=$("${dc[@]}" port "$1" "$2")
    [[ "$address" =~ ^127\.0\.0\.1:[1-9][0-9]*$ ]] || return 1
    echo "${address##*:}"
}
pg=$(port postgres 5432)
redis=$(port redis 6379)
rustfs=$(port rustfs 9000)
echo "project=$MEGA2_IT_PROJECT pg=$pg redis=$redis rustfs=$rustfs"
export MEGA_DATABASE__DB_TYPE=postgres
export MEGA_DATABASE__DB_URL="postgres://mega2:$MEGA2_TEST_PASSWORD@127.0.0.1:$pg/mega2"
export MEGA2_IT_DB_ADMIN_URL="$MEGA_DATABASE__DB_URL"
export MEGA_REDIS__URL="redis://127.0.0.1:$redis"
export MEGA2_IT_RUSTFS_URL="http://127.0.0.1:$rustfs"
stage pg_trgm
scripts/traces_pg_trgm_test.sh --case ci-preflight || rc=1
stage nextest
cp .config/nextest.toml "$TMPDIR/nextest.toml"
printf '\n[profile.default.junit]\npath = "%s.xml"\n' "$MEGA2_IT_PROJECT" >>"$TMPDIR/nextest.toml"
cargo nextest run --workspace --no-fail-fast --config-file "$TMPDIR/nextest.toml" || rc=1
mv "target/nextest/default/$MEGA2_IT_PROJECT.xml" "$out/nextest.xml" || rc=1
stage seam
RUSTFLAGS='--cfg mega2_test_seam' cargo test -p mega2 --test integration_traces -- \
    --test-threads=1 trace_typed_ typed_offline_import:: 2>&1 | tee "$out/seam.log" || rc=1
stage reconcile
python3 tools/buck2/gate_report.py reconcile "$out" || rc=1
exit "$rc"
