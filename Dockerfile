# Build mega2 for the compose stacks (IT + storage-only).
#
# Build context = this repository root (not the parent). From the mega2
# repo root:
#
#   docker compose -p mega2-it -f docker/docker-compose.test.yml --profile app build mega2
#   docker compose -p mega2-trunk -f docker-compose.storage-only.yml build mega2
#
# `.dockerignore` excludes `target/` and other host artifacts so they are never
# sent in the build context.

FROM rust:1.97-bookworm AS builder

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        clang \
        cmake \
        git \
        libssl-dev \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src/mega2
COPY . /src/mega2

ARG TARGETARCH
ARG MEGA2_CARGO_FEATURES=""
# A different checkout can have older source timestamps than the shared Cargo
# cache. Rebuild this package on a Docker cache miss and retain its dependencies.
RUN --mount=type=cache,target=/usr/local/cargo/registry,id=mega2-it-cargo-registry-${TARGETARCH},sharing=locked \
    --mount=type=cache,target=/usr/local/cargo/git,id=mega2-it-cargo-git-${TARGETARCH},sharing=locked \
    --mount=type=cache,target=/src/mega2/target,id=mega2-it-target-${TARGETARCH},sharing=locked \
    cargo clean --release -p mega2 \
    && cargo build --release -p mega2 --features "$MEGA2_CARGO_FEATURES" \
    && cp /src/mega2/target/release/mega2 /usr/local/bin/mega2

FROM debian:bookworm-slim AS runtime

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        libssl3 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 mega2 \
    && useradd --uid 10001 --gid mega2 --no-create-home --home-dir /var/lib/mega2 --shell /usr/sbin/nologin mega2 \
    && install -d -o mega2 -g mega2 /var/lib/mega2 /var/lib/mega2/cache /etc/mega2

COPY --from=builder /usr/local/bin/mega2 /usr/local/bin/mega2
COPY --chmod=0444 config/config.toml /etc/mega2/config.toml
COPY --chmod=0444 config/config-review.toml /etc/mega2/config-review.toml

ENV MEGA_BASE_DIR=/var/lib/mega2 \
    MEGA_CACHE_DIR=/var/lib/mega2/cache \
    MEGA_CONFIG=/etc/mega2/config.toml

USER 10001:10001
EXPOSE 8000 2222
ENTRYPOINT ["/usr/local/bin/mega2"]
CMD ["service", "http", "--host", "0.0.0.0", "-p", "8000"]
